/** 与工作台共用的六类图标。 */
const illustrations = [
  <><path d="M12 10Q22 9 27 14Q34 9 44 10L45 40Q33 40 27 44Q22 40 10 40Z" fill="#dfecfd" stroke="none" />
    <path d="M27 17Q20 12 7 13V39Q19 38 27 43Q35 38 47 39V13Q34 12 27 17Z" fill="#f6faff" />
    <path d="M27 17Q20 12 7 13V39Q19 38 27 43Z" fill="#9fc1eb" />
    <path d="M27 17V42M13 21Q18 21 22 23M13 27Q18 27 22 29M33 23Q37 21 42 21M33 29Q37 27 42 27" />
    <path d="M27 43v2M11 43Q19 42 24 45H30Q36 42 43 43" />
    <path d="m37 5 1.5 3.6L42 10l-3.5 1.4L37 15l-1.5-3.6L32 10l3.5-1.4Z" fill="currentColor" stroke="#f4f8ff" strokeWidth="1.2"/></>,
  <><rect transform="rotate(-12 21 26)" x="10" y="11" width="25" height="33" rx="4" fill="#b3a9df" />
    <rect x="17" y="8" width="26" height="35" rx="4" fill="#fdfbff" />
    <path d="M23 15h12M23 21h10M23 27h5" />
    <circle cx="37" cy="34" r="8.5" fill="#dfd9f5" />
    <path d="M43 40l6 6" strokeWidth="3.2" />
    <path d="M34 34h6"/></>,
  <><path d="M7 16v-5q0-3 3-3h6m22 0h6q3 0 3 3v5m0 22v5q0 3-3 3h-6m-22 0h-6q-3 0-3-3v-5" />
    <rect x="13" y="14" width="28" height="26" rx="4" fill="#f6fdff" />
    <circle cx="22" cy="22" r="3" fill="#8fcac7" />
    <path d="M13 34l7-6 5 4 8-9 8 8v5a4 4 0 0 1-4 4H17a4 4 0 0 1-4-4Z" fill="#8bcac7" />
    <path d="m28 35 3-3" />
    <path d="M5 28h8m28 0h8"/></>,
  <><path fill="#fffaf3" d="M13 5h20l10 10v28a4 4 0 0 1-4 4H13a4 4 0 0 1-4-4V9q0-4 4-4Z" />
    <path fill="#f5ce97" d="M33 5v10h10M15 40V29h4v11Zm8 0V24h4v16Zm8 0V20h4v20Z" />
    <path d="M15 13h11M15 18h8" />
    <path d="m37 39 9-13 4 3-9 13-6 3Z" fill="#edbd7a"/></>,
  <><path d="M27 4C28 19 31 22 46 25c-15 3-18 6-19 21C24 31 21 28 6 25 21 22 24 19 27 4Z" fill="#b5cbe5" />
    <path d="M43 6v10M38 11h10m-35 25v9M8 40h10"/></>,
  <><rect x="9" y="6" width="35" height="41" rx="6" fill="#fafaff" />
    <rect x="15" y="12" width="23" height="9" rx="1" fill="#b5b6e3" />
    <path d="M16 30h7m-3-3v7m12-4h6M16 40h7m10-1h5m-5 3h5"/></>,
] as const;

export function AgentMark({ index }: { index: number }) {
  return <span className={`agent-mark a${index}`} aria-hidden="true">
    <svg viewBox="0 0 54 54">{illustrations[index] ?? illustrations[0]}</svg>
  </span>;
}
