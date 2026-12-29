-- Name: canonical_document; Type: ROW SECURITY; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE kb_catalog.canonical_document ENABLE ROW LEVEL SECURITY;

--
-- Name: document_parse_result; Type: ROW SECURITY; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE kb_catalog.document_parse_result ENABLE ROW LEVEL SECURITY;

--
-- Name: evidence_unit; Type: ROW SECURITY; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE kb_catalog.evidence_unit ENABLE ROW LEVEL SECURITY;

--
-- Name: freshness_snapshot; Type: ROW SECURITY; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE kb_catalog.freshness_snapshot ENABLE ROW LEVEL SECURITY;

--
-- Name: identifier_alias; Type: ROW SECURITY; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE kb_catalog.identifier_alias ENABLE ROW LEVEL SECURITY;

--
-- Name: import_package; Type: ROW SECURITY; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE kb_catalog.import_package ENABLE ROW LEVEL SECURITY;

--
-- Name: malware_scan_result; Type: ROW SECURITY; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE kb_catalog.malware_scan_result ENABLE ROW LEVEL SECURITY;

--
-- Name: material; Type: ROW SECURITY; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE kb_catalog.material ENABLE ROW LEVEL SECURITY;

--
-- Name: material_acl_binding; Type: ROW SECURITY; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE kb_catalog.material_acl_binding ENABLE ROW LEVEL SECURITY;

--
-- Name: retrieval_manifest; Type: ROW SECURITY; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE kb_catalog.retrieval_manifest ENABLE ROW LEVEL SECURITY;

--
-- Name: source; Type: ROW SECURITY; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE kb_catalog.source ENABLE ROW LEVEL SECURITY;

--
-- Name: source_object; Type: ROW SECURITY; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE kb_catalog.source_object ENABLE ROW LEVEL SECURITY;

--
-- Name: source_version; Type: ROW SECURITY; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE kb_catalog.source_version ENABLE ROW LEVEL SECURITY;

--
-- Name: canonical_document space_isolation_v1; Type: POLICY; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE POLICY space_isolation_v1 ON kb_catalog.canonical_document USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: document_parse_result space_isolation_v1; Type: POLICY; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE POLICY space_isolation_v1 ON kb_catalog.document_parse_result USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: evidence_unit space_isolation_v1; Type: POLICY; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE POLICY space_isolation_v1 ON kb_catalog.evidence_unit USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: freshness_snapshot space_isolation_v1; Type: POLICY; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE POLICY space_isolation_v1 ON kb_catalog.freshness_snapshot USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: identifier_alias space_isolation_v1; Type: POLICY; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE POLICY space_isolation_v1 ON kb_catalog.identifier_alias USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: import_package space_isolation_v1; Type: POLICY; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE POLICY space_isolation_v1 ON kb_catalog.import_package USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: malware_scan_result space_isolation_v1; Type: POLICY; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE POLICY space_isolation_v1 ON kb_catalog.malware_scan_result USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: material space_isolation_v1; Type: POLICY; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE POLICY space_isolation_v1 ON kb_catalog.material USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: material_acl_binding space_isolation_v1; Type: POLICY; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE POLICY space_isolation_v1 ON kb_catalog.material_acl_binding USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: retrieval_manifest space_isolation_v1; Type: POLICY; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE POLICY space_isolation_v1 ON kb_catalog.retrieval_manifest USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: source space_isolation_v1; Type: POLICY; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE POLICY space_isolation_v1 ON kb_catalog.source USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: source_object space_isolation_v1; Type: POLICY; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE POLICY space_isolation_v1 ON kb_catalog.source_object USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: source_version space_isolation_v1; Type: POLICY; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE POLICY space_isolation_v1 ON kb_catalog.source_version USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));



SET LOCAL ROLE kb_control_owner;
--
-- Name: access_change; Type: ROW SECURITY; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE kb_control.access_change ENABLE ROW LEVEL SECURITY;

--
-- Name: acl_policy; Type: ROW SECURITY; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE kb_control.acl_policy ENABLE ROW LEVEL SECURITY;

--
-- Name: build_attempt; Type: ROW SECURITY; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE kb_control.build_attempt ENABLE ROW LEVEL SECURITY;

--
-- Name: deletion_obligation; Type: ROW SECURITY; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE kb_control.deletion_obligation ENABLE ROW LEVEL SECURITY;

--
-- Name: knowledge_version; Type: ROW SECURITY; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE kb_control.knowledge_version ENABLE ROW LEVEL SECURITY;

--
-- Name: operation; Type: ROW SECURITY; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE kb_control.operation ENABLE ROW LEVEL SECURITY;

--
-- Name: outbox; Type: ROW SECURITY; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE kb_control.outbox ENABLE ROW LEVEL SECURITY;

--
-- Name: access_change space_isolation_v1; Type: POLICY; Schema: kb_control; Owner: kb_control_owner
--

CREATE POLICY space_isolation_v1 ON kb_control.access_change USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: acl_policy space_isolation_v1; Type: POLICY; Schema: kb_control; Owner: kb_control_owner
--

CREATE POLICY space_isolation_v1 ON kb_control.acl_policy USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: build_attempt space_isolation_v1; Type: POLICY; Schema: kb_control; Owner: kb_control_owner
--

CREATE POLICY space_isolation_v1 ON kb_control.build_attempt USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: deletion_obligation space_isolation_v1; Type: POLICY; Schema: kb_control; Owner: kb_control_owner
--

CREATE POLICY space_isolation_v1 ON kb_control.deletion_obligation USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: knowledge_version space_isolation_v1; Type: POLICY; Schema: kb_control; Owner: kb_control_owner
--

CREATE POLICY space_isolation_v1 ON kb_control.knowledge_version USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: operation space_isolation_v1; Type: POLICY; Schema: kb_control; Owner: kb_control_owner
--

CREATE POLICY space_isolation_v1 ON kb_control.operation USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: outbox space_isolation_v1; Type: POLICY; Schema: kb_control; Owner: kb_control_owner
--

CREATE POLICY space_isolation_v1 ON kb_control.outbox USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: space_registry space_isolation_v1; Type: POLICY; Schema: kb_control; Owner: kb_control_owner
--

CREATE POLICY space_isolation_v1 ON kb_control.space_registry USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));


--
-- Name: space_registry; Type: ROW SECURITY; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE kb_control.space_registry ENABLE ROW LEVEL SECURITY;


SET LOCAL ROLE kb_catalog_owner;
--

SET LOCAL ROLE kb_control_owner;
ALTER TABLE kb_control.cas_publication ENABLE ROW LEVEL SECURITY;
CREATE POLICY control_owner_only ON kb_control.cas_publication TO kb_control_owner USING(true) WITH CHECK(true);
ALTER TABLE kb_control.cas_publication_object ENABLE ROW LEVEL SECURITY;
CREATE POLICY control_owner_only ON kb_control.cas_publication_object TO kb_control_owner USING(true) WITH CHECK(true);
ALTER TABLE kb_control.cas_object_lifecycle ENABLE ROW LEVEL SECURITY;
CREATE POLICY control_owner_only ON kb_control.cas_object_lifecycle TO kb_control_owner USING(true) WITH CHECK(true);
RESET ROLE;

SET LOCAL ROLE kb_catalog_owner;
