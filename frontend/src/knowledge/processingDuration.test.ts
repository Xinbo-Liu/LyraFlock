/** 核对处理时长在毫秒、秒和分钟之间的进位与无效区间。 */
import { expect, it } from 'vitest';
import { processingDuration } from './processingDuration';

it('处理耗时按实际量级分段，进位、缺失和倒序不产生误导', () => {
  const start = '2026-12-26T00:00:00Z';
  const elapsed = (ms: number) => processingDuration(start, new Date(Date.parse(start) + ms).toISOString());
  expect(elapsed(0)).toBe('0 毫秒');
  expect(elapsed(999)).toBe('999 毫秒');
  expect(elapsed(59940)).toBe('59.9 秒');
  expect(elapsed(59960)).toBe('1 分');
  expect(elapsed(5314400)).toBe('1 小时 28 分 34.4 秒');
  expect(elapsed(-1)).toBeNull();
  expect(processingDuration(start, null)).toBeNull();
});
