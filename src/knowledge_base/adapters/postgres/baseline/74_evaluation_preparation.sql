-- 评测拟稿只复用操作状态；固定准备描述与分批持久定义的身份在同一事务绑定。
SET LOCAL ROLE kb_control_owner;
CREATE TABLE kb_control.evaluation_preparation (
    operation_ref uuid PRIMARY KEY REFERENCES kb_control.operation(operation_ref),
    space_ref uuid NOT NULL REFERENCES kb_control.space_registry(space_ref),
    dataset_ref uuid NOT NULL,
    request_canonical_bytes bytea NOT NULL CHECK (octet_length(request_canonical_bytes) BETWEEN 1 AND 65536),
    prepared_definition_digest bytea,
    prepared_result_canonical_bytes bytea CHECK (octet_length(prepared_result_canonical_bytes) BETWEEN 1 AND 1024),
    CHECK ((prepared_definition_digest IS NULL)=(prepared_result_canonical_bytes IS NULL)),
    FOREIGN KEY (space_ref,dataset_ref,prepared_definition_digest)
        REFERENCES kb_control.evaluation_definition(space_ref,dataset_ref,definition_digest)
);
ALTER TABLE kb_control.evaluation_preparation ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_preparation FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_preparation_owner ON kb_control.evaluation_preparation
    TO kb_control_owner USING (true) WITH CHECK (true);

CREATE FUNCTION kb_control.accept_evaluation_preparation_v1(p_request bytea,p_caller_uid bigint,p_authority jsonb DEFAULT NULL)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE value jsonb; op uuid; space uuid; dataset uuid; old kb_control.operation%ROWTYPE;
    head bytea; predecessor bytea; versions uuid[];
BEGIN
    IF p_request IS NULL OR octet_length(p_request) NOT BETWEEN 1 AND 65536 THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_preparation_input_invalid'; END IF;
    value:=convert_from(p_request,'UTF8')::jsonb;
    IF jsonb_typeof(value)<>'object' OR kb_catalog.canonical_json_v1(value)<>p_request
       OR (SELECT array_agg(key ORDER BY key) FROM jsonb_object_keys(value) AS key)<>ARRAY[
         'command_type','created_by','created_by_identity_source','data_basis',
         'dataset_ref','dataset_role','maximum_samples_per_source','operation_ref',
         'organization_context_ref','predecessor_digest','source_version_refs','space_ref']
       OR value->>'command_type'<>'evaluation_dataset.prepare.v1'
       OR COALESCE(value->>'created_by','')!~'^[A-Za-z0-9_-]{1,128}$'
       OR COALESCE(value->>'created_by_identity_source','') NOT IN ('workbench')
       OR COALESCE(value->>'data_basis','') NOT IN ('real','synthetic')
       OR COALESCE(value->>'dataset_role','')<>'version_evaluation'
       OR COALESCE(value->>'maximum_samples_per_source','')!~'^[0-9]+$'
       OR (value->>'maximum_samples_per_source')::integer NOT BETWEEN 1 AND 50
       OR EXISTS(SELECT 1 FROM unnest(ARRAY['operation_ref','space_ref','dataset_ref','organization_context_ref']) AS key
           WHERE COALESCE(jsonb_typeof(value->key),'null')<>'string')
       OR jsonb_typeof(value->'source_version_refs')<>'array'
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_preparation_input_invalid'; END IF;
    op:=(value->>'operation_ref')::uuid; space:=(value->>'space_ref')::uuid;
    dataset:=(value->>'dataset_ref')::uuid;
    PERFORM kb_control.require_evaluation_dataset_scope_v1(space,value->>'organization_context_ref',
        ARRAY(SELECT jsonb_array_elements_text(p_authority#>'{actor,effective_scope_refs}')));
    PERFORM kb_control.require_management_access_context_v1(p_authority,space,'evaluation_dataset.prepare.v1',value);
    IF p_authority IS NOT NULL AND (
        (value->>'created_by_identity_source',value->>'created_by',value->>'organization_context_ref')
        IS DISTINCT FROM (p_authority#>>'{actor,identity_source}',p_authority#>>'{actor,user_account_ref}',
                          p_authority#>>'{actor,organization_context_ref}')
        OR EXISTS(SELECT 1 FROM jsonb_array_elements_text(value->'source_version_refs') version
            WHERE NOT kb_catalog.source_version_visible_v1(space,version::uuid,p_authority->'actor'))
    ) THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115,1112944691);
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
        'administrative_operation:'||op::text,0));
    SELECT * INTO old FROM kb_control.operation WHERE operation_ref=op;
    IF FOUND THEN
        IF old.command_type<>'evaluation_dataset.prepare.v1' OR old.request_digest<>sha256(p_request)
           OR old.space_ref<>space OR old.accepted_authority->'actor' IS DISTINCT FROM p_authority->'actor'
           THEN RAISE EXCEPTION USING MESSAGE='operation_request_conflict'; END IF;
        RETURN;
    END IF;
    SELECT array_agg(item::uuid ORDER BY item::uuid) INTO versions
      FROM jsonb_array_elements_text(value->'source_version_refs') AS item;
    IF COALESCE(cardinality(versions),0)<1 OR to_jsonb(versions)<>value->'source_version_refs'
       OR cardinality(versions)<>(SELECT count(DISTINCT item) FROM unnest(versions) AS item)
       OR EXISTS(SELECT 1 FROM unnest(versions||ARRAY[dataset]) AS item
           WHERE get_byte(uuid_send(item),6)>>4<>7 OR get_byte(uuid_send(item),8)>>6<>2)
       OR NOT kb_control.evaluation_sources_available_v1(space,versions,false)
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_preparation_sources_unavailable'; END IF;
    predecessor:=decode(substr(value->>'predecessor_digest',8),'hex');
    IF predecessor IS NOT NULL AND octet_length(predecessor)<>32 THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_preparation_input_invalid'; END IF;
    SELECT COALESCE(current_draft_digest,current_definition_digest) INTO head FROM kb_control.evaluation_dataset
      WHERE (space_ref,dataset_ref)=(space,dataset);
    IF predecessor IS DISTINCT FROM head THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_definition_head_changed'; END IF;
    INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,caller_uid,state,accepted_authority)
      VALUES(op,space,'evaluation_dataset.prepare.v1',sha256(p_request),p_caller_uid,'accepted',p_authority);
    INSERT INTO kb_control.evaluation_preparation(operation_ref,space_ref,dataset_ref,request_canonical_bytes)
      VALUES(op,space,dataset,p_request);
END;
$$;
REVOKE ALL ON FUNCTION kb_control.accept_evaluation_preparation_v1(bytea,bigint,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.accept_evaluation_preparation_v1(bytea,bigint,jsonb) TO kb_control_service;

CREATE FUNCTION kb_control.claim_evaluation_preparation_v1(p_operation_ref uuid)
RETURNS TABLE(request_canonical_bytes bytea,accepted_at timestamptz,prepared_result_canonical_bytes bytea)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE item kb_control.operation%ROWTYPE;
BEGIN
    -- 会话锁只覆盖原操作；事务在领取后提交，文件读取期间不占用空间行锁。
    IF NOT pg_catalog.pg_try_advisory_lock(pg_catalog.hashtextextended('evaluation_preparation:'||p_operation_ref::text,0))
    THEN RETURN; END IF;
    SELECT * INTO item FROM kb_control.operation WHERE operation_ref=p_operation_ref FOR UPDATE;
    IF NOT FOUND OR item.command_type<>'evaluation_dataset.prepare.v1' THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_preparation_unavailable'; END IF;
    IF item.state IN ('succeeded','failed_terminal','failed_retryable') THEN RETURN; END IF;
    UPDATE kb_control.operation SET state='running' WHERE operation_ref=p_operation_ref;
    RETURN QUERY SELECT preparation.request_canonical_bytes,item.accepted_at,preparation.prepared_result_canonical_bytes
      FROM kb_control.evaluation_preparation AS preparation WHERE preparation.operation_ref=p_operation_ref;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.claim_evaluation_preparation_v1(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.claim_evaluation_preparation_v1(uuid) TO kb_control_service;

CREATE FUNCTION kb_control.bind_evaluation_preparation_definition_v1(p_operation_ref uuid,p_definition bytea,p_result bytea)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE item kb_control.evaluation_preparation%ROWTYPE; request jsonb; result jsonb; identity bytea; organization text;
BEGIN
    SELECT * INTO item FROM kb_control.evaluation_preparation WHERE operation_ref=p_operation_ref FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='evaluation_preparation_unavailable'; END IF;
    IF NOT EXISTS(SELECT 1 FROM kb_control.operation WHERE operation_ref=p_operation_ref AND state='running')
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_preparation_not_running'; END IF;
    IF octet_length(p_result) NOT BETWEEN 1 AND 1024 THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_preparation_result_invalid'; END IF;
    request:=convert_from(item.request_canonical_bytes,'UTF8')::jsonb;
    result:=convert_from(p_result,'UTF8')::jsonb; identity:=sha256(p_definition);
    IF kb_catalog.canonical_json_v1(result)<>p_result OR result->>'definition_digest'<>'sha256:'||encode(identity,'hex')
       OR (SELECT array_agg(key ORDER BY key) FROM jsonb_object_keys(result) AS key)<>ARRAY[
           'definition_digest','new_sample_count','non_retrievable_count','retained_sample_count','unselected_material_count']
       OR EXISTS(SELECT 1 FROM jsonb_each(result) AS field
           WHERE field.key<>'definition_digest' AND (jsonb_typeof(field.value)<>'number' OR field.value::text!~'^[0-9]+$'))
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_preparation_result_invalid'; END IF;
    IF item.prepared_definition_digest IS NOT NULL THEN
        IF item.prepared_definition_digest<>identity OR item.prepared_result_canonical_bytes<>p_result
        THEN RAISE EXCEPTION USING MESSAGE='evaluation_preparation_input_changed'; END IF;
        RETURN;
    END IF;
    SELECT COALESCE(registry.organization_context_ref,request->>'organization_context_ref') INTO STRICT organization
      FROM kb_control.space_registry registry WHERE registry.space_ref=item.space_ref;
    IF identity=decode(substr(request->>'predecessor_digest',8),'hex') THEN
        -- 没有覆盖缺口时沿用原修订，不把同一修订改写成自己的后继。
        PERFORM kb_control.read_evaluation_definition_v1(item.space_ref,organization,
            item.dataset_ref,identity);
    ELSE
        PERFORM kb_control.prepare_evaluation_definition_v1(item.space_ref,organization,
            item.dataset_ref,p_definition,decode(substr(request->>'predecessor_digest',8),'hex'),
            request->>'created_by_identity_source',request->>'created_by');
    END IF;
    UPDATE kb_control.evaluation_preparation SET prepared_definition_digest=identity,prepared_result_canonical_bytes=p_result
      WHERE operation_ref=p_operation_ref;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.bind_evaluation_preparation_definition_v1(uuid,bytea,bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.bind_evaluation_preparation_definition_v1(uuid,bytea,bytea) TO kb_control_service;

CREATE FUNCTION kb_control.finish_evaluation_preparation_v1(p_operation_ref uuid,p_failure text,p_unknown boolean)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE item kb_control.evaluation_preparation%ROWTYPE; operation kb_control.operation%ROWTYPE; ready boolean;
BEGIN
    SELECT * INTO operation FROM kb_control.operation WHERE operation_ref=p_operation_ref FOR UPDATE;
    SELECT * INTO item FROM kb_control.evaluation_preparation WHERE operation_ref=p_operation_ref;
    IF NOT FOUND OR operation.command_type<>'evaluation_dataset.prepare.v1' THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_preparation_unavailable'; END IF;
    IF operation.state IN ('succeeded','failed_terminal','failed_retryable') THEN RETURN; END IF;
    IF p_unknown THEN
        UPDATE kb_control.operation SET state='result_unknown' WHERE operation_ref=p_operation_ref;
        RETURN;
    END IF;
    IF p_failure IS NULL THEN
        IF item.prepared_definition_digest IS NULL THEN
            RAISE EXCEPTION USING MESSAGE='evaluation_preparation_incomplete'; END IF;
        SELECT content_ready INTO ready FROM kb_control.read_evaluation_definition_v1(item.space_ref,
            convert_from(item.request_canonical_bytes,'UTF8')::jsonb->>'organization_context_ref',
            item.dataset_ref,item.prepared_definition_digest);
        IF ready IS DISTINCT FROM true THEN RAISE EXCEPTION USING MESSAGE='evaluation_preparation_incomplete'; END IF;
    ELSIF p_failure!~'^evaluation_[a-z0-9_]{1,110}$' THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_preparation_failure_invalid';
    END IF;
    UPDATE kb_control.operation SET state=CASE WHEN p_failure IS NULL THEN 'succeeded' ELSE 'failed_terminal' END,
        result_digest=CASE WHEN p_failure IS NULL THEN sha256(item.prepared_result_canonical_bytes)
            ELSE sha256(convert_to(p_failure,'UTF8')) END,
        failure_code=p_failure,completed_at=clock_timestamp() WHERE operation_ref=p_operation_ref;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.finish_evaluation_preparation_v1(uuid,text,boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.finish_evaluation_preparation_v1(uuid,text,boolean) TO kb_control_service;

CREATE FUNCTION kb_control.read_evaluation_preparation_v1(p_operation_ref uuid,p_organization_context_ref text,
    p_effective_scope_refs text[] DEFAULT '{}'::text[])
RETURNS TABLE(request_canonical_bytes bytea,prepared_result_canonical_bytes bytea)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE item kb_control.evaluation_preparation%ROWTYPE;
BEGIN
    SELECT * INTO item FROM kb_control.evaluation_preparation WHERE operation_ref=p_operation_ref;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='evaluation_preparation_unavailable'; END IF;
    PERFORM kb_control.require_evaluation_dataset_scope_v1(item.space_ref,p_organization_context_ref,p_effective_scope_refs);
    RETURN QUERY SELECT item.request_canonical_bytes,item.prepared_result_canonical_bytes;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.read_evaluation_preparation_v1(uuid,text,text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_evaluation_preparation_v1(uuid,text,text[]) TO kb_control_service;
RESET ROLE;
