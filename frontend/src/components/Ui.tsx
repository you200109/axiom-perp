import type { CSSProperties, ReactNode } from 'react';
import { AlertTriangle, Inbox, LoaderCircle, RefreshCw } from 'lucide-react';

type Tone = 'neutral' | 'positive' | 'negative' | 'warning' | 'info' | 'accent';

export function Card({
  children,
  className = '',
  as: Tag = 'section',
}: {
  children: ReactNode;
  className?: string;
  as?: 'section' | 'div' | 'article';
}) {
  return <Tag className={`card ${className}`}>{children}</Tag>;
}

export function PanelHeader({
  eyebrow,
  title,
  subtitle,
  actions,
}: {
  eyebrow?: string;
  title: string;
  subtitle?: string;
  actions?: ReactNode;
}) {
  return (
    <div className="panel-header">
      <div>
        {eyebrow && <div className="eyebrow">{eyebrow}</div>}
        <h2>{title}</h2>
        {subtitle && <p>{subtitle}</p>}
      </div>
      {actions && <div className="panel-actions">{actions}</div>}
    </div>
  );
}

export function Badge({
  children,
  tone = 'neutral',
  dot = false,
  className = '',
}: {
  children: ReactNode;
  tone?: Tone;
  dot?: boolean;
  className?: string;
}) {
  return (
    <span className={`badge badge-${tone} ${className}`}>
      {dot && <i className="badge-dot" aria-hidden="true" />}
      {children}
    </span>
  );
}

export function Button({
  children,
  variant = 'secondary',
  size = 'md',
  loading = false,
  disabled = false,
  onClick,
  type = 'button',
  title,
  className = '',
}: {
  children: ReactNode;
  variant?: 'primary' | 'secondary' | 'ghost' | 'danger';
  size?: 'sm' | 'md';
  loading?: boolean;
  disabled?: boolean;
  onClick?: () => void;
  type?: 'button' | 'submit';
  title?: string;
  className?: string;
}) {
  return (
    <button
      type={type}
      className={`btn btn-${variant} btn-${size} ${className}`}
      onClick={onClick}
      disabled={disabled || loading}
      title={title}
    >
      {loading && <LoaderCircle size={15} className="spin" aria-hidden="true" />}
      {children}
    </button>
  );
}

export function Spinner({ label = '正在加载' }: { label?: string }) {
  return (
    <div className="loading-block" role="status">
      <LoaderCircle size={22} className="spin" aria-hidden="true" />
      <span>{label}</span>
    </div>
  );
}

export function SkeletonBlock({ height = 120 }: { height?: number }) {
  return <div className="skeleton" style={{ height }} aria-hidden="true" />;
}

export function EmptyState({
  title,
  description,
  icon,
  action,
}: {
  title: string;
  description?: string;
  icon?: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className="empty-state">
      <div className="empty-icon">{icon ?? <Inbox size={21} aria-hidden="true" />}</div>
      <strong>{title}</strong>
      {description && <p>{description}</p>}
      {action && <div>{action}</div>}
    </div>
  );
}

export function ErrorPanel({
  message,
  onRetry,
  title = '数据加载失败',
}: {
  message: string;
  onRetry?: () => void;
  title?: string;
}) {
  return (
    <div className="error-panel" role="alert">
      <div className="error-icon">
        <AlertTriangle size={19} aria-hidden="true" />
      </div>
      <div>
        <strong>{title}</strong>
        <p>{message}</p>
        {onRetry && (
          <Button size="sm" onClick={onRetry}>
            <RefreshCw size={13} aria-hidden="true" />
            重试
          </Button>
        )}
      </div>
    </div>
  );
}

export function MetricCard({
  label,
  value,
  hint,
  tone = 'neutral',
  icon,
  progress,
  className = '',
}: {
  label: string;
  value: ReactNode;
  hint?: ReactNode;
  tone?: Tone;
  icon?: ReactNode;
  progress?: number;
  className?: string;
}) {
  return (
    <div className={`metric-card ${className}`}>
      <div className="metric-top">
        <span className="metric-label">{label}</span>
        {icon && <span className={`metric-icon tone-${tone}`}>{icon}</span>}
      </div>
      <div className={`metric-value tone-${tone}`}>{value}</div>
      {hint && <div className="metric-hint">{hint}</div>}
      {progress != null && (
        <div className="mini-track" aria-hidden="true">
          <span
            className={`mini-fill fill-${tone}`}
            style={{ width: `${Math.max(0, Math.min(100, progress))}%` }}
          />
        </div>
      )}
    </div>
  );
}

export function ProgressBar({
  value,
  max = 100,
  tone = 'accent',
  label,
  valueLabel,
}: {
  value: number;
  max?: number;
  tone?: Tone;
  label?: string;
  valueLabel?: string;
}) {
  const percent = max > 0 ? Math.max(0, Math.min(100, (value / max) * 100)) : 0;
  return (
    <div className="progress-row">
      {(label || valueLabel) && (
        <div className="progress-labels">
          <span>{label}</span>
          <span>{valueLabel}</span>
        </div>
      )}
      <div
        className="progress-track"
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={max}
        aria-valuenow={value}
        aria-label={label ?? '进度'}
      >
        <span className={`progress-fill fill-${tone}`} style={{ width: `${percent}%` }} />
      </div>
    </div>
  );
}

export function Toggle({
  checked,
  onChange,
  label,
  description,
  disabled = false,
}: {
  checked: boolean;
  onChange: (checked: boolean) => void;
  label: string;
  description?: string;
  disabled?: boolean;
}) {
  return (
    <label className={`toggle-row ${disabled ? 'is-disabled' : ''}`}>
      <span>
        <strong>{label}</strong>
        {description && <small>{description}</small>}
      </span>
      <input
        type="checkbox"
        checked={checked}
        onChange={(event) => onChange(event.target.checked)}
        disabled={disabled}
      />
      <i className="toggle-ui" aria-hidden="true" />
    </label>
  );
}

export function FormulaPill({
  children,
  tone = 'neutral',
}: {
  children: ReactNode;
  tone?: Tone;
}) {
  return <span className={`formula-pill tone-${tone}`}>{children}</span>;
}

export function ConfidenceRing({
  value,
  size = 54,
}: {
  value: number;
  size?: number;
}) {
  const safe = Math.max(0, Math.min(100, value));
  const style = { '--ring-angle': `${safe * 3.6}deg`, width: size, height: size } as CSSProperties;
  return (
    <div className="confidence-ring" style={style}>
      <span>{Math.round(safe)}</span>
    </div>
  );
}
