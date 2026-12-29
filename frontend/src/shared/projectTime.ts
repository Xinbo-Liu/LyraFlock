/** 项目时间：按上海时间显示；精确比较保留原始小数秒，期限输入仍编辑到分钟。 */
import type { BootstrapData } from '../api/client';

export const PROJECT_DISPLAY_TIMEZONE: BootstrapData['display_timezone'] = 'Asia/Shanghai';
export const PROJECT_TIME_LABEL = '上海时间（Asia/Shanghai）';

type TimePrecision = 'minute' | 'second' | 'millisecond';
function displayFormatter(precision: TimePrecision, compact: boolean) {
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: PROJECT_DISPLAY_TIMEZONE, year: compact ? undefined : 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: precision === 'minute' ? undefined : '2-digit',
    fractionalSecondDigits: precision === 'millisecond' ? 3 : undefined, hourCycle: 'h23'
  });
}
const displayFormatters = {
  minute: { full: displayFormatter('minute', false), compact: displayFormatter('minute', true) },
  second: { full: displayFormatter('second', false), compact: displayFormatter('second', true) },
  millisecond: { full: displayFormatter('millisecond', false), compact: displayFormatter('millisecond', true) }
};
const clockOptions: Intl.DateTimeFormatOptions = {
  timeZone: PROJECT_DISPLAY_TIMEZONE, hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'
};
const clockFormatter = new Intl.DateTimeFormat('zh-CN', clockOptions);
const preciseClock = new Intl.DateTimeFormat('zh-CN', { ...clockOptions, fractionalSecondDigits: 3 });

/** 只有多条记录都属于同一个上海日期时才能共用日期标题。 */
export function commonProjectDay(values: string[]): string | null {
  if (values.length < 2) return null;
  let day = '';
  for (const instant of values) {
    if (projectTimeKey(instant) === null) return null;
    const date = toProjectDateTimeLocal(instant).slice(0, 10);
    if (day && day !== date) return null;
    day = date;
  }
  return day;
}

/** 已按上海日期分组的记录只显示时分秒，完整时间留在详情。 */
export function formatProjectClock(instant: string, precision: 'second' | 'millisecond' = 'second'): string {
  return (precision === 'millisecond' ? preciseClock : clockFormatter).format(absoluteTime(instant).date);
}

const inputFormatter = new Intl.DateTimeFormat('en-US', {
  timeZone: PROJECT_DISPLAY_TIMEZONE, year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23'
});

function absoluteTime(value: string): { date: Date; key: bigint } {
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})$/.exec(value);
  if (!match) {
    throw new RangeError('时间必须是带时区的 ISO 时间');
  }
  const [, yearText, monthText, dayText, hourText, minuteText, secondText, fraction = '', zone] = match;
  const [year, month, day, hour, minute, second] = [yearText, monthText, dayText, hourText, minuteText, secondText].map(Number);
  const calendar = new Date(0);
  calendar.setUTCFullYear(year, month - 1, day);
  calendar.setUTCHours(hour, minute, second, 0);
  if (calendar.getUTCFullYear() !== year || calendar.getUTCMonth() + 1 !== month || calendar.getUTCDate() !== day
    || calendar.getUTCHours() !== hour || calendar.getUTCMinutes() !== minute || calendar.getUTCSeconds() !== second) {
    throw new RangeError('时间日历值无效');
  }
  let offsetMinutes = 0;
  if (zone !== 'Z') {
    const offsetHours = Number(zone.slice(1, 3));
    const offsetRemainder = Number(zone.slice(4, 6));
    if (offsetHours > 14 || offsetRemainder > 59 || (offsetHours === 14 && offsetRemainder !== 0)) {
      throw new RangeError('时区偏移无效');
    }
    offsetMinutes = (zone[0] === '+' ? 1 : -1) * (offsetHours * 60 + offsetRemainder);
  }
  const wholeSecond = calendar.getTime() - offsetMinutes * 60_000;
  const date = new Date(wholeSecond + Number(fraction.padEnd(3, '0').slice(0, 3)));
  if (!Number.isFinite(date.getTime())) throw new RangeError('时间无效');
  // Date 只供显示；比较从整秒与原始小数构造，避免同一毫秒内的记录被当成等时刻。
  return { date, key: BigInt(wholeSecond) * 1_000_000n + BigInt(fraction.padEnd(9, '0')) };
}

/** 返回临时比较键；缺失或非法时刻无法参与时间先后判断。 */
export function projectTimeKey(value: unknown): bigint | null {
  if (typeof value !== 'string' || !value) return null;
  try { return absoluteTime(value).key; } catch { return null; }
}

export function compareProjectTimes(left: unknown, right: unknown): -1 | 0 | 1 | null {
  const leftKey = projectTimeKey(left), rightKey = projectTimeKey(right);
  if (leftKey === null || rightKey === null) return null;
  return leftKey < rightKey ? -1 : leftKey > rightKey ? 1 : 0;
}

export function formatProjectTime(value: unknown, options: { fallback?: string; compact?: boolean; precision?: TimePrecision } = {}): string {
  if (typeof value !== 'string' || !value) return options.fallback ?? '—';
  try {
    const formatters = displayFormatters[options.precision ?? 'minute'];
    const formatted = (options.compact ? formatters.compact : formatters.full).format(absoluteTime(value).date);
    return `${formatted}（上海时间）`;
  } catch {
    return '时间无效';
  }
}

/** 聊天气泡按上海自然日缩写，跨年保留年份。完整时间由消息的 time 元素提供。 */
export function formatChatTime(value: string | undefined, now = new Date()): string {
  if (!value || projectTimeKey(value) === null) return formatProjectTime(value, { fallback: '时间未知' });
  const stamp = toProjectDateTimeLocal(value);
  const today = toProjectDateTimeLocal(now.toISOString());
  if (stamp.slice(0, 10) === today.slice(0, 10)) return stamp.slice(11);
  return stamp.slice(stamp.slice(0, 4) === today.slice(0, 4) ? 5 : 0).replaceAll('-', '/').replace('T', ' ');
}

/** 列表仅显示今天的时分或日历日期，完整上海时间保留在提示中。 */
export function formatRecentTime(value: string, now = new Date()): string {
  if (projectTimeKey(value) === null) return formatProjectTime(value);
  const stamp = toProjectDateTimeLocal(value);
  const today = toProjectDateTimeLocal(now.toISOString());
  if (stamp.slice(0, 10) === today.slice(0, 10)) return stamp.slice(11);
  if (stamp.slice(0, 10) === toProjectDateTimeLocal(new Date(now.getTime() - 86_400_000).toISOString()).slice(0, 10)) return '昨天';
  return stamp.slice(stamp.slice(0, 4) === today.slice(0, 4) ? 5 : 0, 10).replaceAll('-', '/');
}

export function toProjectDateTimeLocal(value: string): string {
  const fields = Object.fromEntries(inputFormatter.formatToParts(absoluteTime(value).date).map(part => [part.type, part.value]));
  return `${fields.year}-${fields.month}-${fields.day}T${fields.hour}:${fields.minute}`;
}
