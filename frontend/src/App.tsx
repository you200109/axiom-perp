import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Activity,
  CandlestickChart,
  FlaskConical,
  LayoutDashboard,
  RefreshCw,
  Settings2,
  ShieldAlert,
  Sparkles,
  Wifi,
  WifiOff,
} from 'lucide-react';
import { api } from './api';
import { dataSourceLabel, errorMessage } from './format';
import { Backtest } from './pages/Backtest';
import { Dashboard } from './pages/Dashboard';
import { Optimizer } from './pages/Optimizer';
import { Paper } from './pages/Paper';
import { Risk } from './pages/Risk';
import { Settings } from './pages/Settings';
import { SYMBOLS, TIMEFRAMES } from './types';
import type { AppSettings, Health, Section } from './types';

const NAV: Array<{ key: Section; label: string; hint: string; icon: typeof LayoutDashboard }> = [
  { key: 'dashboard', label: '行情工作台', hint: '结构 · 流动性 · 信号', icon: LayoutDashboard },
  { key: 'backtest', label: '策略回测', hint: '逐笔成交与权益曲线', icon: FlaskConical },
  { key: 'optimizer', label: '自动优化', hint: '参数搜索 + 样本外验证', icon: Sparkles },
  { key: 'paper', label: '模拟交易', hint: '纸盘执行闭环', icon: Activity },
  { key: 'risk', label: '风控中心', hint: '仓位 · 回撤 · 熔断', icon: ShieldAlert },
  { key: 'settings', label: '系统设置', hint: '策略与执行参数', icon: Settings2 },
];

const SECTION_KEYS = NAV.map((item) => item.key);

function sectionFromHash(): Section {
  const raw = window.location.hash.replace(/^#\/?/, '').split('?')[0];
  return (SECTION_KEYS as string[]).includes(raw) ? (raw as Section) : 'dashboard';
}

function readStored(key: string, fallback: string): string {
  try {
    return window.localStorage.getItem(key) || fallback;
  } catch {
    return fallback;
  }
}

function store(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Storage may be unavailable in private mode; selection still works in memory.
  }
}

function formatClock(value: Date): string {
  return value.toLocaleTimeString('zh-CN', { hour12: false });
}

export default function App() {
  const [section, setSection] = useState<Section>(() => sectionFromHash());
  const [settings, setSettings] = useState<AppSettings | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const [offline, setOffline] = useState(false);
  const [symbol, setSymbol] = useState(() => readStored('axiom.symbol', SYMBOLS[0]));
  const [timeframe, setTimeframe] = useState(() => readStored('axiom.timeframe', TIMEFRAMES[2]));
  const [refreshToken, setRefreshToken] = useState(0);
  const [source, setSource] = useState('');
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null);
  const [navOpen, setNavOpen] = useState(false);
  const [settingsError, setSettingsError] = useState<string | null>(null);
  const [settingsReload, setSettingsReload] = useState(0);
  const sidebarRef = useRef<HTMLElement | null>(null);
  const navToggleRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    const onHash = () => setSection(sectionFromHash());
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);

  const navigate = useCallback((next: Section) => {
    setSection(next);
    setNavOpen(false);
    if (sectionFromHash() !== next) window.location.hash = `#/${next}`;
  }, []);

  const loadSettings = useCallback(() => {
    setSettingsError(null);
    api
      .settings()
      .then((loaded) => {
        setSettings(loaded);
        setSymbol((current) => {
          const options = loaded.trading.symbols.length > 0 ? loaded.trading.symbols : SYMBOLS;
          return options.includes(current) ? current : loaded.trading.default_symbol;
        });
        if (TIMEFRAMES.includes(loaded.trading.timeframe)) setTimeframe(loaded.trading.timeframe);
      })
      .catch((reason: unknown) => {
        setSettings(null);
        setSettingsError(errorMessage(reason));
      });
  }, []);

  useEffect(() => {
    loadSettings();
  }, [loadSettings, settingsReload]);

  useEffect(() => {
    if (!navOpen) return undefined;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setNavOpen(false);
        navToggleRef.current?.focus();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [navOpen]);

  useEffect(() => {
    const mq = window.matchMedia('(max-width: 1080px)');
    const syncInert = () => {
      if (sidebarRef.current) sidebarRef.current.inert = mq.matches && !navOpen;
    };
    syncInert();
    mq.addEventListener('change', syncInert);
    return () => mq.removeEventListener('change', syncInert);
  }, [navOpen]);

  const loadHealth = useCallback(() => {
    api
      .health()
      .then((result) => {
        setHealth(result);
        setOffline(false);
        setUpdatedAt(new Date());
      })
      .catch(() => {
        setHealth(null);
        setOffline(true);
      });
  }, []);

  useEffect(() => {
    loadHealth();
    const timer = window.setInterval(loadHealth, 30_000);
    return () => window.clearInterval(timer);
  }, [loadHealth]);

  const refresh = useCallback(() => {
    setRefreshToken((value) => value + 1);
    loadHealth();
  }, [loadHealth]);

  const onSymbol = (value: string) => {
    setSymbol(value);
    store('axiom.symbol', value);
    setRefreshToken((count) => count + 1);
  };

  const onTimeframe = (value: string) => {
    setTimeframe(value);
    store('axiom.timeframe', value);
    setRefreshToken((count) => count + 1);
  };

  const onSourceChange = useCallback((next: string) => {
    setSource(next);
    setUpdatedAt(new Date());
  }, []);

  const onPaperMarketChange = useCallback((nextSymbol: string, nextTimeframe: string) => {
    setSymbol(nextSymbol);
    store('axiom.symbol', nextSymbol);
    setTimeframe(nextTimeframe);
    store('axiom.timeframe', nextTimeframe);
    setRefreshToken((count) => count + 1);
  }, []);

  const onSettingsSaved = useCallback((next: AppSettings) => {
    setSettings(next);
    setSettingsError(null);
    const options = next.trading.symbols.length > 0 ? next.trading.symbols : SYMBOLS;
    setSymbol((current) => (options.includes(current) ? current : next.trading.default_symbol));
    if (TIMEFRAMES.includes(next.trading.timeframe)) setTimeframe(next.trading.timeframe);
    setRefreshToken((value) => value + 1);
  }, []);

  const activeNav = useMemo(() => NAV.find((item) => item.key === section) ?? NAV[0], [section]);
  const live = Boolean(health?.live_trading_enabled);

  return (
    <div className="app-shell">
      {navOpen && (
        <div className="sidebar-backdrop" onClick={() => setNavOpen(false)} aria-hidden="true" />
      )}
      <aside id="app-sidebar" ref={sidebarRef} className={`app-sidebar${navOpen ? ' is-open' : ''}`}>
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">
            <CandlestickChart size={19} />
          </span>
          <span className="brand-copy">
            <strong>AXIOM</strong>
            <small>永续 SMC 终端</small>
          </span>
        </div>

        <nav className="app-nav" aria-label="主导航">
          {NAV.map((item) => {
            const Icon = item.icon;
            const active = item.key === section;
            return (
              <button
                key={item.key}
                type="button"
                className={`nav-item${active ? ' is-active' : ''}`}
                onClick={() => navigate(item.key)}
                aria-current={active ? 'page' : undefined}
              >
                <Icon size={17} aria-hidden="true" />
                <span>
                  <strong>{item.label}</strong>
                  <small>{item.hint}</small>
                </span>
              </button>
            );
          })}
        </nav>

        <div className="sidebar-foot">
          <div className={`mode-chip${live ? ' is-live' : ''}`}>
            {live ? <Wifi size={14} aria-hidden="true" /> : <WifiOff size={14} aria-hidden="true" />}
            <span>
              <strong>{live ? '实盘通道已解锁' : '仅纸盘模式'}</strong>
              <small>{live ? '请确认风控阈值' : '实盘默认硬门锁死'}</small>
            </span>
          </div>
          <p className="sidebar-version">
            v{health?.version ?? '0.1.0'} · 数据源 {source ? dataSourceLabel(source) : '—'}
          </p>
        </div>
      </aside>

      <div className="app-body">
        <header className="topbar">
          <button
            ref={navToggleRef}
            type="button"
            className="nav-toggle"
            onClick={() => setNavOpen((value) => !value)}
            aria-label="切换导航"
            aria-expanded={navOpen}
            aria-controls="app-sidebar"
          >
            <LayoutDashboard size={18} />
          </button>
          <div className="topbar-title">
            <span className="eyebrow">当前视图</span>
            <h1>{activeNav.label}</h1>
          </div>
          <div className="topbar-controls">
            <label className="select-field">
              <span>交易对</span>
              <select value={symbol} onChange={(event) => onSymbol(event.target.value)}>
                {(settings?.trading.symbols.length ? settings.trading.symbols : SYMBOLS).map((item) => (
                  <option key={item} value={item}>
                    {item}
                  </option>
                ))}
              </select>
            </label>
            <div className="segmented" role="group" aria-label="周期">
              {TIMEFRAMES.map((item) => (
                <button
                  key={item}
                  type="button"
                  className={item === timeframe ? 'is-active' : ''}
                  aria-pressed={item === timeframe}
                  onClick={() => onTimeframe(item)}
                >
                  {item}
                </button>
              ))}
            </div>
            <button
              type="button"
              className="icon-btn"
              onClick={refresh}
              title="刷新全部数据"
              aria-label="刷新全部数据"
            >
              <RefreshCw size={16} />
            </button>
            <span className={`health-pill${offline ? ' is-offline' : ' is-ok'}`}>
              <i aria-hidden="true" />
              {offline ? '后端离线' : `后端正常${updatedAt ? ' · ' + formatClock(updatedAt) : ''}`}
            </span>
          </div>
        </header>

        <main className="app-main">
          {settingsError && (
            <div className="inline-warning error" role="alert" style={{ marginBottom: 16 }}>
              <ShieldAlert size={15} />
              <span>系统设置加载失败：{settingsError}</span>
              <button type="button" onClick={() => setSettingsReload((value) => value + 1)}>重试</button>
            </div>
          )}
          {section === 'dashboard' && (
            <Dashboard
              symbol={symbol}
              timeframe={timeframe}
              refreshToken={refreshToken}
              onSourceChange={onSourceChange}
            />
          )}
          {section === 'backtest' && (
            <Backtest symbol={symbol} timeframe={timeframe} refreshToken={refreshToken} />
          )}
          {section === 'optimizer' && <Optimizer symbol={symbol} timeframe={timeframe} />}
          {section === 'paper' && (
            <Paper settings={settings} refreshToken={refreshToken} onMarketChange={onPaperMarketChange} />
          )}
          {section === 'risk' && <Risk settings={settings} refreshToken={refreshToken} />}
          {section === 'settings' && <Settings onSaved={onSettingsSaved} />}
        </main>
      </div>
    </div>
  );
}
