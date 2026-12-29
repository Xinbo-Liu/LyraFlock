/** 仅在提交使用期限时加载 IANA 墙钟转换，拒绝无法唯一确定的时刻。 */
import { Temporal } from '@js-temporal/polyfill';
import { PROJECT_DISPLAY_TIMEZONE } from './projectTime';

export function fromProjectDateTimeLocal(value: string): string {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(value)) throw new RangeError('时间格式无效');
  const plain = Temporal.PlainDateTime.from(value);
  // 上海历史夏令时的空缺和重叠墙钟都不能用于确认权利期限。
  return plain.toZonedDateTime(PROJECT_DISPLAY_TIMEZONE, { disambiguation: 'reject' })
    .toInstant().toString({ fractionalSecondDigits: 6 });
}

export function projectExpiryAfterStart(expiresAt: string, validFrom: string): boolean {
  return Temporal.Instant.compare(Temporal.Instant.from(expiresAt), Temporal.Instant.from(validFrom)) > 0;
}
