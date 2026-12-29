/** 同一绝对时间和使用期限不因浏览器所在时区改变含义。 */
import { expect, it } from 'vitest';
import { commonProjectDay, compareProjectTimes, formatChatTime, formatProjectTime, projectTimeKey, toProjectDateTimeLocal } from './projectTime';
import { fromProjectDateTimeLocal } from './projectTimeInput';

it('聊天时间按上海午夜划分今天，跨日和跨年保留可辨日期', () => {
  const now = new Date('2026-12-28T16:10:00Z');
  expect(formatChatTime('2026-12-28T16:02:15Z', now)).toBe('00:02');
  expect(formatChatTime('2026-12-28T15:59:59Z', now)).toBe('12/28 23:59');
  expect(formatChatTime('2025-12-28T16:02:15Z', now)).toBe('2025/12/29 00:02');
  expect(formatChatTime(undefined, now)).toBe('时间未知');
  expect(formatChatTime('no date', now)).toBe('时间无效');
});

it('列表仅在多个有效时间属于同一个上海日期时合并标题', () => {
  const start = '2026-10-09T16:00:00Z';
  expect(commonProjectDay([start, '2026-10-10T03:00:00+08:00'])).toBe('2026-10-10');
  for (const values of [[], [start], [start, 'invalid'], [start, '2026-10-09T15:59:59Z']]) {
    expect(commonProjectDay(values)).toBeNull();
  }
});

it('按北京时间显示 UTC 时刻并将使用期限写回六位微秒 UTC', () => {
  expect(formatProjectTime('2026-09-27T16:30:00.000000Z')).toBe('2026/09/28 00:30（上海时间）');
  expect(formatProjectTime('2026-09-27T16:30:00.000000Z', { compact: true })).toBe('09/28 00:30（上海时间）');
  expect(toProjectDateTimeLocal('2026-09-27T16:30:00.000000Z')).toBe('2026-09-28T00:30');
  expect(fromProjectDateTimeLocal('2026-09-28T00:30')).toBe('2026-09-27T16:30:00.000000Z');
});

it('拒绝无时区输入和上海历史夏令时不存在或重复的墙钟', () => {
  expect(formatProjectTime('2026-09-28T00:30')).toBe('时间无效');
  expect(formatProjectTime('2026-02-30T00:30:00Z')).toBe('时间无效');
  expect(formatProjectTime('2026-09-28T00:30:00+14:01')).toBe('时间无效');
  expect(() => fromProjectDateTimeLocal('1991-04-14T02:30')).toThrow(RangeError);
  expect(() => fromProjectDateTimeLocal('1991-09-15T01:30')).toThrow(RangeError);
});

it('秒级显示截去小数，紧凑布局不改变精度，默认仍显示分钟', () => {
  expect(formatProjectTime('2026-10-09T15:59:59.999999999Z', { precision: 'second' }))
    .toBe('2026/10/09 23:59:59（上海时间）');
  expect(formatProjectTime('2026-10-09T16:00:01Z', { precision: 'second', compact: true }))
    .toBe('10/10 00:00:01（上海时间）');
  expect(formatProjectTime('2026-10-09T16:00:01Z')).toBe('2026/10/10 00:00（上海时间）');
  expect(formatProjectTime('2026-10-10T00:00:01+08:00', { precision: 'second' }))
    .toBe('2026/10/10 00:00:01（上海时间）');
  expect(formatProjectTime(undefined, { precision: 'second', fallback: '未提供' })).toBe('未提供');
});

it('按完整小数秒比较整秒、同毫秒内记录与同一时刻的不同偏移', () => {
  expect(compareProjectTimes('2026-10-09T00:00:01Z', '2026-10-09T00:00:01.900000Z')).toBe(-1);
  expect(compareProjectTimes('2026-10-09T00:00:01.123001Z', '2026-10-09T00:00:01.123999Z')).toBe(-1);
  expect(compareProjectTimes('2026-10-09T00:00:01.123999999Z', '2026-10-09T00:00:01.123999998Z')).toBe(1);
  expect(compareProjectTimes('2026-10-09T00:00:01.123999Z', '2026-10-09T08:00:01.123999000+08:00')).toBe(0);
  expect(compareProjectTimes('2026-10-09T00:00:59.9Z', '2026-10-09T00:01:00Z')).toBe(-1);
  expect(compareProjectTimes('1969-12-31T23:59:59.999999999Z', '1970-01-01T00:00:00Z')).toBe(-1);
  // 小年份仍使用真实日历，不触发 Date 的 1900 年偏移。
  expect(compareProjectTimes('0099-12-31T23:59:59Z', '0100-01-01T00:00:00Z')).toBe(-1);
});

it('缺失、越界日历和非法时区返回未知，不能参与保留期或范围判断', () => {
  for (const value of [null, undefined, '', 'not-a-time', '2026-02-30T00:00:00Z',
    '2026-10-09T24:00:00Z', '2026-10-09T00:00:60Z', '2026-10-09T00:00:00+15:00',
    '2026-10-09T00:00:00.1234567890Z']) {
    expect(projectTimeKey(value)).toBeNull();
    expect(compareProjectTimes(value, '2026-10-09T00:00:00Z')).toBeNull();
  }
});
