/** 操作图标采用统一坐标和线条；可访问名称由外层按钮或链接提供。 */
const shapes = {
  panel: <><rect x="3" y="4" width="18" height="16" rx="3" />
    <path d="M9 4v16"/></>,
  home: <><rect x="3" y="3" width="7.5" height="7.5" rx="1.8" />
    <rect x="14" y="3" width="7" height="7.5" rx="1.8" />
    <rect x="3" y="14" width="7.5" height="7" rx="1.8" />
    <rect x="14" y="14" width="7" height="7" rx="1.8"/></>,
  spark: <><path d="M10.3 3.6c1.4 6.2 2.4 7.2 8.6 8.6-6.2 1.4-7.2 2.4-8.6 8.6-1.4-6.2-2.4-7.2-8.6-8.6 6.2-1.4 7.2-2.4 8.6-8.6Z" />
    <path d="M19 2v6m-3-3h6M20 17v4m-2-2h4"/></>,
  library: <><path d="M4 4v16m4-16v16m3.5-14v14M14 5l4-1 4 15-4 1-4-15Z"/></>,
  scan: <><path d="M3 9V5a2 2 0 0 1 2-2h4m6 0h4a2 2 0 0 1 2 2v4m0 6v4a2 2 0 0 1-2 2h-4m-6 0H5a2 2 0 0 1-2-2v-4M2 12h20M7 16h7M7 8h10"/></>,
  tasks: <><rect x="5" y="4.5" width="14.5" height="16.5" rx="2.5" />
    <rect x="8.5" y="2.5" width="7.5" height="4" rx="1.4" fill="var(--base,#f7f9fc)" />
    <path d="m9 13.2 2.2 2.2 4.4-4.6"/></>,
  gear: <><path d="m10 2.8 4 .1.6 2.2 1.7.9 2.3-.6 2 3.4-1.6 1.7v2.8l1.6 1.6-2 3.5-2.3-.6-1.7.9-.6 2.3h-4l-.6-2.3-1.7-.9-2.3.6-2-3.5 1.6-1.6v-2.8L3.4 8.8l2-3.4 2.3.6 1.7-.9Z" />
    <circle cx="12" cy="12" r="3.3"/></>,
  book: <><path d="M12 6.4c-2.7-1.7-6.1-2.2-10-1.7v14c4-.6 7.3-.1 10 1.5 2.6-1.6 6-2.1 10-1.5v-14c-4-.5-7.3 0-10 1.7Zm0 0v13.7"/></>,
  chat: <><path d="M21 11.4c0 4.6-4 8.3-9 8.3a10 10 0 0 1-4.4-1L3 20l1.2-4.2A8 8 0 0 1 3 11.4C3 6.8 7 3.2 12 3.2s9 3.6 9 8.2Z"/></>,
  bell: <><path d="M18.5 9.5a6.5 6.5 0 1 0-13 0c0 6.2-2.4 5.7-2.4 7.7h17.8c0-2-2.4-1.5-2.4-7.7ZM9.8 20a2.6 2.6 0 0 0 4.4 0"/></>,
  chart: <><path d="M4 3v16q0 1 1 1h16M9 15v-5m5 5V5m5 10V8"/></>,
  image: <><rect x="3" y="3.5" width="18" height="17" rx="3" />
    <circle cx="8.2" cy="9.2" r="1.6" />
    <path d="m3.7 17 4.5-4 3.2 2.5 5-5 4.5 4.4"/></>,
  brain: <><path d="M9 18h6m-5 3h4M8.5 15c-.5-2-3.4-3.1-3.4-6.6a6.9 6.9 0 1 1 13.8 0c0 3.5-3 4.6-3.4 6.6M12 15v-5m-2-1 2 2 2-2"/></>,
  tools: <><path d="M4 3h5v5H4zm11 13h5v5h-5zM4 16h5v5H4z" />
    <path d="m17.5 2 3.5 3.5L17.5 9 14 5.5Z" /></>,
  send: <><path d="M12 20V4M5 11l7-7 7 7" strokeWidth="2.2"/></>,
  right: <><path d="m9.5 6.5 5.4 5.5-5.4 5.5"/></>,
  dots: <><g fill="currentColor" stroke="none"><circle cx="5" cy="12" r="1.6" />
    <circle cx="12" cy="12" r="1.6" />
    <circle cx="19" cy="12" r="1.6" />
    </g></>,
  more: <><circle cx="4" cy="12" r="1" /><circle cx="12" cy="12" r="1" /><circle cx="20" cy="12" r="1" /></>,
  settings: <><path d="M4 7h7m4 0h5M4 17h3m4 0h9" /><circle cx="13" cy="7" r="2" /><circle cx="9" cy="17" r="2" /></>,
  help: <><circle cx="12" cy="12" r="9" /><path d="M9.1 9a3 3 0 0 1 5.8 1c0 2-3 2-3 4M12 17h.01" /></>,
  user: <><circle cx="12" cy="8" r="4" /><path d="M4 21v-2a8 8 0 0 1 16 0v2" /></>,
  workbench: <><rect x="3" y="4" width="18" height="16" rx="3" /><path d="M3 10h18M9 10v10" /></>,
  fold: <><rect x="3" y="3" width="18" height="18" rx="2" /><path d="M3 8h18m-12 7 3-3 3 3" /></>,
  unfold: <><rect x="3" y="3" width="18" height="18" rx="2" /><path d="M3 8h18m-12 4 3 3 3-3" /></>,
  history: <><path d="M3 11a9 9 0 1 1 2.6 7M3 4v7h7M12 7v5l3 2" /></>,
  upload: <><rect x="3" y="3" width="18" height="18" rx="2" /><circle cx="8" cy="8" r="1" /><path d="m3 17 5-5 4 4m0-5 4-4 4 4m-4-4v10" /></>,
  download: <path d="M12 3v12m-4-4 4 4 4-4M4 16v4h16v-4" />,
  minus: <path d="M5 12h14" />,
  add: <path d="M12 5v14M5 12h14" />,
  copy: <><rect x="8" y="8" width="12" height="13" rx="2" /><path d="M16 8V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h3" /></>,
  attachment: <path d="m20 10.5-8.25 8.25a5.25 5.25 0 0 1-7.42-7.42l8-8a3.5 3.5 0 0 1 4.95 4.95l-8 8a1.75 1.75 0 0 1-2.48-2.48l7.25-7.25" />,
  steps: <><circle cx="6.5" cy="6.5" r="2.5" /><path d="M6.5 9v4a4 4 0 0 0 4 4H14M12 6.5h6" /><circle cx="17" cy="17" r="2.5" /></>,
  file: <><path d="M6 3.5h7.5L18.5 9v10a1.5 1.5 0 0 1-1.5 1.5H6A1.5 1.5 0 0 1 4.5 19V5A1.5 1.5 0 0 1 6 3.5Z" />
    <path d="M13 3.5V9h5.5M8 12.5h7m-7 3.5h5" /></>,
  reference: <path d="M10 3 8 21M16 3l-2 18M4 9h16M3 15h16" />,
  check: <path d="m5 12 4 4L19 6" />,
  back: <path d="M20 12H4m7-7-7 7 7 7" />,
  arrow: <path d="M4 12h15m-6-6 6 6-6 6" />,
  expand: <path d="m6 9 6 6 6-6" />,
  reset: <path d="M3 10a9 9 0 1 1 2 8M3 4v6h6" />,
  close: <path d="m6 6 12 12M18 6 6 18" />,
  trash: <><path d="M3 6h18M9 6V4h6v2M5 6l1 14h12l1-14M10 10v6M14 10v6" /></>,
  search: <><circle cx="10.5" cy="10.5" r="6.5" /><path d="m16 16 5 5" /></>,
  refresh: <><path d="M20 7v5h-5M4 17v-5h5" /><path d="M6 7a7 7 0 0 1 12-1l2 3M4 15l2 3a7 7 0 0 0 12-1" /></>,
  info: <><circle cx="12" cy="12" r="9" /><path d="M12 11v6M12 7h.01" /></>,
};

export function Icon({ name }: { name: keyof typeof shapes }) {
  return <svg className="control-icon" width="16" height="16" viewBox="0 0 24 24" fill="none"
    stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    {shapes[name]}</svg>;
}
