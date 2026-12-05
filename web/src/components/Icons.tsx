import type { SVGProps } from "react";

type IconProps = SVGProps<SVGSVGElement> & { size?: number };

function Base({ size = 18, className = "ico", children, ...props }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.65}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      aria-hidden="true"
      {...props}
    >
      {children}
    </svg>
  );
}

export function LeafIcon(props: IconProps) {
  return (
    <Base {...props}>
      <path d="M12 20c0-8 2-13 8-16 1 7-2 11-8 11M12 17C7 17 4 13 4 8c5 0 8 3 8 9" />
    </Base>
  );
}

export function ConsoleIcon(props: IconProps) {
  return (
    <Base {...props}>
      <rect x="3" y="4" width="18" height="14" rx="2" />
      <path d="M7 10h2l2-3 3 6 2-3h2M9 21h6" />
    </Base>
  );
}

export function PlayIcon(props: IconProps) {
  return (
    <Base {...props}>
      <path d="m8 5 12 7-12 7Z" />
    </Base>
  );
}

export function ClockIcon(props: IconProps) {
  return (
    <Base {...props}>
      <circle cx="12" cy="12" r="9" />
      <path d="M12 7v5l3 2" />
    </Base>
  );
}

export function ListIcon(props: IconProps) {
  return (
    <Base {...props}>
      <rect x="5" y="3" width="14" height="18" rx="2" />
      <path d="M9 8h6m-6 4h6m-6 4h4" />
    </Base>
  );
}

export function ArrowRightIcon(props: IconProps) {
  return (
    <Base {...props}>
      <path d="M4 12h15m-6-6 6 6-6 6" />
    </Base>
  );
}

export function ArrowUpIcon(props: IconProps) {
  return (
    <Base {...props}>
      <path d="M12 20V5m-6 6 6-6 6 6" />
    </Base>
  );
}

export function CheckIcon(props: IconProps) {
  return (
    <Base {...props}>
      <path d="m5 12 4 4L19 6" />
    </Base>
  );
}

export function GitIcon(props: IconProps) {
  return (
    <Base {...props}>
      <circle cx="6" cy="5" r="2" />
      <circle cx="6" cy="19" r="2" />
      <circle cx="18" cy="7" r="2" />
      <path d="M6 7v10m0-4h6c4 0 6-2 6-4" />
    </Base>
  );
}

export function MetricIcon(props: IconProps) {
  return (
    <Base {...props}>
      <path d="M4 20V5m0 15h16M8 16v-4m5 4V9m5 7V5" />
    </Base>
  );
}

export function TraceIcon(props: IconProps) {
  return (
    <Base {...props}>
      <path d="m3 8 9-5 9 5-9 5Zm0 4 9 5 9-5M3 16l9 5 9-5" />
    </Base>
  );
}

export function ShieldIcon(props: IconProps) {
  return (
    <Base {...props}>
      <path d="m12 2 8 4v6c0 5-5 8-8 10-3-2-8-5-8-10V6Z" />
      <path d="m8 12 3 3 5-6" />
    </Base>
  );
}

export function ChevronRightIcon(props: IconProps) {
  return (
    <Base {...props}>
      <path d="m9 5 7 7-7 7" />
    </Base>
  );
}

export function AlertTriangleIcon(props: IconProps) {
  return (
    <Base {...props}>
      <path d="M10.3 4.4L2.8 17.5a2 2 0 0 0 1.7 3h15a2 2 0 0 0 1.7-3L13.7 4.4a2 2 0 0 0-3.4 0z" />
      <path d="M12 9.5v4.2" />
      <circle cx="12" cy="16.8" r="0.6" fill="currentColor" />
    </Base>
  );
}

export function InfoCircleIcon(props: IconProps) {
  return (
    <Base {...props}>
      <circle cx="12" cy="12" r="9" />
      <path d="M12 10.5v5.2" />
      <circle cx="12" cy="7.5" r="0.6" fill="currentColor" />
    </Base>
  );
}

export function ExternalLinkIcon(props: IconProps) {
  return (
    <Base {...props}>
      <path d="M14 5h5v5" />
      <path d="M19 5l-8.5 8.5" />
      <path d="M17 13.5V18a1.5 1.5 0 0 1-1.5 1.5H6A1.5 1.5 0 0 1 4.5 18V8.5A1.5 1.5 0 0 1 6 7h4.5" />
    </Base>
  );
}

export function PowerAlertIcon(props: IconProps) {
  return (
    <Base {...props}>
      <path d="M12 3v8" />
      <path d="M6.8 6.8a7.5 7.5 0 1 0 10.4 0" />
    </Base>
  );
}

export function CloseIcon(props: IconProps) {
  return (
    <Base {...props}>
      <path d="M6 6l12 12" />
      <path d="M18 6l-12 12" />
    </Base>
  );
}
