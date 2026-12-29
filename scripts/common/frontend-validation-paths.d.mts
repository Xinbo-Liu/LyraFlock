/** 前端验证输出解析器的静态调用合同。 */

export const FRONTEND_VALIDATION_EVIDENCE_ENVIRONMENT: 'LYRAFLOCK_AGENT_TEST__EVIDENCE_ROOT';
export const FRONTEND_VALIDATION_JUNIT_ENVIRONMENT: 'LYRAFLOCK_AGENT_TEST__VITEST_JUNIT_OUTPUT';

export interface FrontendValidationPaths {
  readonly distRoot: string;
  readonly viteCacheRoot: string;
  readonly junitPath?: string;
}

export function resolveFrontendValidationPaths(
  project: 'business-workbench',
  command: 'build' | 'serve' | 'test',
  environment?: Readonly<Record<string, string | undefined>>,
): Readonly<FrontendValidationPaths> | undefined;
