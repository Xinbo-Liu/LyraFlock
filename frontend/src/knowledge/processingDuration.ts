/** 用同一条服务端历史的起止时间计算耗时，缺失或时序异常时留空。 */
export function processingDuration(start?: string | null, end?: string | null): string | null {
  if (!start || !end) return null;
  const ms = Date.parse(end) - Date.parse(start);
  if (!Number.isFinite(ms) || ms < 0) return null;
  if (ms < 1000) return `${ms} 毫秒`;
  // 先统一到十分之一秒再拆分，避免出现「1 分 60.0 秒」。
  const tenths = Math.round(ms / 100);
  const hours = Math.floor(tenths / 36000);
  const minutes = Math.floor(tenths / 600) % 60;
  const seconds = (tenths % 600) / 10;
  return [hours && `${hours} 小时`, minutes && `${minutes} 分`, seconds && `${seconds.toFixed(1)} 秒`]
    .filter(Boolean).join(' ');
}
