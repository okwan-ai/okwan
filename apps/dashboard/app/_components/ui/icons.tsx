/** Inline stroke icons. Decorative: the control carries the label. */
type P = { className?: string };
const base = {
  width: 18, height: 18, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor",
  strokeWidth: 1.75, strokeLinecap: "round" as const, strokeLinejoin: "round" as const, "aria-hidden": true,
};

export const IconHome = ({ className }: P) => (
  <svg {...base} className={className}><path d="M3 10.5 12 3l9 7.5" /><path d="M5 9.5V21h14V9.5" /></svg>
);
export const IconStore = ({ className }: P) => (
  <svg {...base} className={className}><path d="M4 9h16l-1.5-5h-13z" /><path d="M5 9v11h14V9" /><path d="M10 20v-6h4v6" /></svg>
);
export const IconAlert = ({ className }: P) => (
  <svg {...base} className={className}><path d="M12 3 2 20h20z" /><path d="M12 10v4" /><path d="M12 17h.01" /></svg>
);
export const IconKey = ({ className }: P) => (
  <svg {...base} className={className}><circle cx="8" cy="15" r="4" /><path d="m11 12 9-9" /><path d="m17 6 3 3" /></svg>
);
export const IconAgent = ({ className }: P) => (
  <svg {...base} className={className}><rect x="4" y="7" width="16" height="12" rx="3" /><path d="M12 3v4" /><path d="M9 13h.01M15 13h.01" /></svg>
);
export const IconPlug = ({ className }: P) => (
  <svg {...base} className={className}><path d="M9 3v5M15 3v5" /><path d="M6 8h12v3a6 6 0 0 1-12 0z" /><path d="M12 17v4" /></svg>
);
export const IconMenu = ({ className }: P) => (
  <svg {...base} className={className}><path d="M4 7h16M4 12h16M4 17h16" /></svg>
);
export const IconClose = ({ className }: P) => (
  <svg {...base} className={className}><path d="M6 6l12 12M18 6 6 18" /></svg>
);
export const IconCopy = ({ className }: P) => (
  <svg {...base} className={className}><rect x="9" y="9" width="11" height="11" rx="2" /><path d="M5 15V5a2 2 0 0 1 2-2h8" /></svg>
);
export const IconCheck = ({ className }: P) => (
  <svg {...base} className={className}><path d="m5 12 4.5 4.5L19 7" /></svg>
);
export const IconChevron = ({ className }: P) => (
  <svg {...base} className={className}><path d="m9 6 6 6-6 6" /></svg>
);
export const IconPlay = ({ className }: P) => (
  <svg {...base} className={className}><path d="M7 5v14l11-7z" /></svg>
);
export const IconPlus = ({ className }: P) => (
  <svg {...base} className={className}><path d="M12 5v14M5 12h14" /></svg>
);
export const IconSignOut = ({ className }: P) => (
  <svg {...base} className={className}><path d="M15 4h4v16h-4" /><path d="M10 8l-4 4 4 4" /><path d="M6 12h10" /></svg>
);
export const IconSearch = ({ className }: P) => (
  <svg {...base} className={className}><circle cx="11" cy="11" r="6.5" /><path d="m20 20-4.2-4.2" /></svg>
);
export const IconDownload = ({ className }: P) => (
  <svg {...base} className={className}><path d="M12 4v11" /><path d="m7 10 5 5 5-5" /><path d="M5 20h14" /></svg>
);
export const IconTerminal = ({ className }: P) => (
  <svg {...base} className={className}><rect x="3" y="4" width="18" height="16" rx="2" /><path d="m7 9 3 3-3 3" /><path d="M13 15h4" /></svg>
);
export const IconGear = ({ className }: P) => (
  <svg {...base} className={className}><circle cx="12" cy="12" r="3" /><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z" /></svg>
);
export const IconLock = ({ className }: P) => (
  <svg {...base} className={className}><rect x="5" y="11" width="14" height="10" rx="2" /><path d="M8 11V7a4 4 0 0 1 8 0v4" /></svg>
);
export const IconHelp = ({ className }: P) => (
  <svg {...base} className={className}><path d="M4 5h16v11H9l-5 4z" /><path d="M9.5 9a2.5 2.5 0 0 1 4.9.7c0 1.6-2.4 1.8-2.4 3.3" /><path d="M12 15.5h.01" /></svg>
);
export const IconSend = ({ className }: P) => (
  <svg {...base} className={className}><path d="M4 12 20 4l-6 16-3-7z" /><path d="m11 13 9-9" /></svg>
);

/* The owner's design (§9 2026-11-06): the sidebar's own icons, as drawn in
 * the mockup, a little heavier than the inline set. */
const nav = { ...base, width: 22, height: 22, strokeWidth: 2, className: "shrink-0" };
export const NavHome = () => (
  <svg {...nav}><path d="M3.5 10.6 12 3.6l8.5 7" /><path d="M5.6 9.1v10a1.4 1.4 0 0 0 1.4 1.4h3.4v-5.2h3.2v5.2H17a1.4 1.4 0 0 0 1.4-1.4v-10" /></svg>
);
/* Each place has its own shape, so no two rows look alike. */
export const NavFindings = () => (
  <svg {...nav}><path d="M12 3.4 20.6 12 12 20.6 3.4 12Z" /><path d="M12 8.7v3.8" /><path d="M12 15.5h.01" strokeWidth={2.8} /></svg>
);
/* Open items: a clipboard of what is still to do. */
export const NavOpen = () => (
  <svg {...nav}><rect x="5" y="4.6" width="14" height="16" rx="2.6" /><path d="M9.2 3.2h5.6v3H9.2Z" /><path d="M8.8 11h6.4M8.8 15h4" /></svg>
);
export const NavMerchants = () => (
  <svg {...nav}><path d="M3.6 9.4 5.2 4.6h13.6l1.6 4.8" /><path d="M3.6 9.4a2.8 2.8 0 0 0 5.6 0 2.8 2.8 0 0 0 5.6 0 2.8 2.8 0 0 0 5.6 0" /><path d="M5.2 12v8.2h13.6V12" /><path d="M10 20.2v-4.6h4v4.6" /></svg>
);
export const NavIntegrations = () => (
  <svg {...nav}><path d="M9 3v4.6M15 3v4.6" /><path d="M6.4 7.6h11.2v3.6a5.6 5.6 0 0 1-11.2 0Z" /><path d="M12 16.8V21" /></svg>
);
export const NavAgents = () => (
  <svg {...nav}><rect x="4.4" y="8" width="15.2" height="11.6" rx="3.2" /><path d="M12 4.8V8" /><circle cx="12" cy="3.6" r="1.2" /><path d="M9.4 13h.01M14.6 13h.01" strokeWidth={2.8} /><path d="M10 16.4h4" /><path d="M2.4 12.4v2.8M21.6 12.4v2.8" /></svg>
);
/* Get started: a compass, the way in. */
export const NavStart = () => (
  <svg {...nav}><circle cx="12" cy="12" r="8.6" /><path d="m15.4 8.6-2.1 4.7-4.7 2.1 2.1-4.7Z" /></svg>
);
export const NavApi = () => (
  <svg {...nav}><path d="m8.4 7-5 5 5 5" /><path d="m15.6 7 5 5-5 5" /><path d="m13.6 4.6-3.2 14.8" /></svg>
);
export const IconBell = () => (
  <svg {...base} width={33} height={33} strokeWidth={1.9}><path d="M6 9.5a6 6 0 1 1 12 0c0 5.6 2.4 7.4 2.4 7.4H3.6S6 15.1 6 9.5" /><path d="M10 20.2a2.2 2.2 0 0 0 4 0" /></svg>
);
export const IconCalendar = () => (
  <svg {...base} width={22} height={22} strokeWidth={1.9}><rect x="3.6" y="5" width="16.8" height="15.4" rx="2.6" /><path d="M3.6 10h16.8M8 3v4M16 3v4" /></svg>
);
export const IconClock = () => (
  <svg {...base} width={20} height={20} strokeWidth={1.9}><circle cx="12" cy="12" r="8.6" /><path d="M12 7.6V12l3 2" /></svg>
);
export const IconArrowRight = ({ className }: P) => (
  <svg {...base} width={20} height={20} strokeWidth={2.4} className={className}><path d="M5 12h13" /><path d="m13 6.5 5.5 5.5-5.5 5.5" /></svg>
);
export const IconPaperPlane = () => (
  <svg {...base} width={24} height={24} strokeWidth={2}><path d="M21 3 10.2 13.8" /><path d="M21 3 14.2 21l-4-7.2L3 9.8Z" /></svg>
);
/** A document with an arrow rising out of it: importing a file. */
export const IconFileUp = ({ className }: P) => (
  <svg {...base} className={className}><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" /><path d="M14 3v5h5" /><path d="M12 18v-6" /><path d="m9.5 14.5 2.5-2.5 2.5 2.5" /></svg>
);
/** A grid of rows and columns: an imported spreadsheet. */
export const IconSheet = ({ className }: P) => (
  <svg {...base} className={className}><rect x="3.5" y="4.5" width="17" height="15" rx="2" /><path d="M3.5 9.5h17" /><path d="M3.5 14.5h17" /><path d="M9.5 9.5v10" /></svg>
);
