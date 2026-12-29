import { useEffect, useMemo, useState } from 'react';
import {
  Activity,
  AlertOctagon,
  CheckCircle2,
  CircleDollarSign,
  Gauge,
  Layers3,
  Percent,
  RefreshCw,
  Shield,
  ShieldAlert,
  TrendingDown,
  Wallet,
} from 'lucide-react';
import { api } from '../api';
import { errorMessage, formatCurrency, formatSigned, formatTime, pnlTone } from '../format';
import type { AppSettings, PaperState } from '../types';
import {
  Badge,
  Button,
  Card,
  ErrorPanel,
  MetricCard,
  PanelHeader,
  ProgressBar,
  SkeletonBlock,
} from '../components/Ui';

interface RiskProps {
  settings: AppSettings | null;
  refreshToken: number;
}

function RingGauge({
  value,
  label,
  detail,
  tone,
}: {
  value: number;
  label: string;
  detail: string;
  tone: 'positive' | 'warning' | 'negative' | 'accent';
}) {
  const safe = Math.max(0, Math.min(100, value));
  const radius = 44;
  const circumference = 2 * Math.PI * radius;
  return (
    <div className="ring-gauge">
      <svg viewBox="0 0 112 112" role="img" aria-label={`${label} ${safe.toFixed(0)}%`}>
        <circle cx="56" cy="56" r={radius} className="ring-track" />
        <circle
          cx="56"
          cy="56"
          r={radius}
          className={`ring-value stroke-${tone}`}
          strokeDasharray={`${(safe / 100) * circumference} ${circumference}`}
        />
      </svg>
      <div className="ring-center">
        <strong>{safe.toFixed(0)}<small>%</small></strong>
      </div>
      <div className="ring-copy">
        <strong>{label}</strong>
        <span>{detail}</span>
      </div>
    </div>
  );
}

export function Risk({ settings, refreshToken }: RiskProps) {
  const [paper, setPaper] = useState<PaperState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    api
      .paper()
      .then((next) => {
        if (cancelled) return;
        setPaper(next);
        setError(null);
      })
      .catch((reason: unknown) => {
        if (!cancelled) setError(errorMessage(reason));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [refreshToken, reload]);

  const diagnostics = useMemo(() => {
    if (!paper || !settings) return [];
    const equity = Math.max(1, paper.equity);
    const dailyLimit = settings.trading.daily_loss_limit_pct;
    const dailyLoss = paper.risk.daily_pnl < 0 ? Math.abs(paper.risk.daily_pnl) : 0;
    const dailyUsage = Math.min(100, (dailyLoss / (equity * dailyLimit / 100 || 1)) * 100);
    const drawdownUsage = Math.min(100, (paper.risk.drawdown_pct / Math.max(0.01, settings.trading.max_drawdown_pct)) * 100);
    return [
      {
        title: '单日亏损额度',
        status: dailyUsage >= 100 ? '触发' : dailyUsage > 60 ? '关注' : '正常',
        ok: dailyUsage < 100,
        detail: `已使用 ${dailyUsage.toFixed(1)}%：${formatCurrency(dailyLoss)} / ${formatCurrency(equity * dailyLimit / 100)}`,
        value: dailyUsage,
      },
      {
        title: '峰值回撤闸门',
        status: drawdownUsage >= 100 ? '触发' : drawdownUsage > 60 ? '关注' : '正常',
        ok: drawdownUsage < 100,
        detail: `当前回撤 ${paper.risk.drawdown_pct.toFixed(2)}%，上限 ${settings.trading.max_drawdown_pct.toFixed(1)}%`,
        value: drawdownUsage,
      },
      {
        title: '持仓数量约束',
        status: paper.positions.length >= settings.trading.max_open_positions ? '已达上限' : '正常',
        ok: paper.positions.length < settings.trading.max_open_positions,
        detail: `${paper.positions.length} / ${settings.trading.max_open_positions} 个持仓`,
        value: (paper.positions.length / Math.max(1, settings.trading.max_open_positions)) * 100,
      },
      {
        title: '全局熔断开关',
        status: paper.risk.kill_switch ? '已触发' : '未触发',
        ok: !paper.risk.kill_switch,
        detail: paper.risk.kill_switch ? '策略已停止接收新订单' : '所有风险约束均处于可执行状态',
        value: paper.risk.kill_switch ? 100 : 0,
      },
    ];
  }, [paper, settings]);

  if (error && !paper) {
    return (
      <div className="page">
        <ErrorPanel message={error} title="风控状态暂不可用" onRetry={() => setReload((value) => value + 1)} />
      </div>
    );
  }

  if (!paper || !settings) {
    return (
      <div className="page">
        <div className="page-heading">
          <div>
            <div className="eyebrow">风险控制</div>
            <h1>风控中心</h1>
            <p>正在汇总账户风险与全局约束。</p>
          </div>
        </div>
        <div className="stats-grid">
          {Array.from({ length: 5 }).map((_, index) => (
            <SkeletonBlock key={index} height={112} />
          ))}
        </div>
        <SkeletonBlock height={420} />
      </div>
    );
  }

  const equity = Math.max(1, paper.equity);
  const dailyLimitAmount = (equity * settings.trading.daily_loss_limit_pct) / 100;
  const dailyLoss = paper.risk.daily_pnl < 0 ? Math.abs(paper.risk.daily_pnl) : 0;
  const dailyUsage = Math.min(100, (dailyLoss / Math.max(1, dailyLimitAmount)) * 100);
  const drawdownUsage = Math.min(100, (paper.risk.drawdown_pct / Math.max(0.01, settings.trading.max_drawdown_pct)) * 100);
  const exposureUsage = Math.min(100, Math.max(0, paper.risk.exposure_pct));
  const positionUsage = Math.min(100, (paper.positions.length / Math.max(1, settings.trading.max_open_positions)) * 100);
  const maxRiskPerTrade = (equity * settings.trading.risk_per_trade_pct) / 100;
  const safetyTone = paper.risk.kill_switch ? 'negative' : dailyUsage > 70 || drawdownUsage > 70 ? 'warning' : 'positive';

  return (
    <div className="page">
      <div className="page-heading">
        <div>
          <div className="eyebrow">风险控制</div>
          <h1>风控中心</h1>
          <p>账户层、策略层与执行层三重约束 · 最近同步 {formatTime(paper.updated_at, false)}</p>
        </div>
        <div className="heading-actions">
          <Badge tone={paper.running ? 'positive' : 'neutral'} dot>
            {paper.running ? '引擎运行中' : '引擎已停止'}
          </Badge>
          <Button onClick={() => setReload((value) => value + 1)} loading={loading}>
            <RefreshCw size={14} />
            刷新风控状态
          </Button>
        </div>
      </div>

      {error && (
        <div className="inline-warning error">
          <AlertOctagon size={15} />
          {error}
        </div>
      )}

      <div className={`risk-hero risk-hero-${safetyTone}`}>
        <div className="risk-hero-icon">
          {paper.risk.kill_switch ? <ShieldAlert size={28} /> : <Shield size={28} />}
        </div>
        <div>
          <div className="eyebrow">组合安全</div>
          <h2>
            {paper.risk.kill_switch
              ? '熔断已触发，策略暂停接收新订单'
              : safetyTone === 'warning'
                ? '风险预算接近阈值，请保持关注'
                : '全部风险闸门正常，未发现越限'}
          </h2>
          <p>
            以模拟账户权益 {formatCurrency(paper.equity)} 为基数实时计算；所有新开仓在进入撮合前都会重新执行本页约束。
          </p>
        </div>
        <div className="risk-hero-score">
          <span>风险预算占用</span>
          <strong>{Math.max(dailyUsage, drawdownUsage, exposureUsage, positionUsage).toFixed(0)}%</strong>
          <em>最高单项</em>
        </div>
      </div>

      <div className="stats-grid risk-stats">
        <MetricCard
          label="账户权益"
          value={formatCurrency(paper.equity)}
          hint={`可用余额 ${formatCurrency(paper.balance)}`}
          tone="neutral"
          icon={<Wallet size={16} />}
        />
        <MetricCard
          label="当日盈亏"
          value={`${formatSigned(paper.risk.daily_pnl)} USDT`}
          hint={`止损线 -${formatCurrency(dailyLimitAmount)}`}
          tone={pnlTone(paper.risk.daily_pnl)}
          icon={<CircleDollarSign size={16} />}
        />
        <MetricCard
          label="当前回撤"
          value={`${paper.risk.drawdown_pct.toFixed(2)}%`}
          hint={`硬上限 ${settings.trading.max_drawdown_pct.toFixed(1)}%`}
          tone={drawdownUsage > 70 ? 'negative' : drawdownUsage > 40 ? 'warning' : 'positive'}
          icon={<TrendingDown size={16} />}
        />
        <MetricCard
          label="组合敞口"
          value={`${paper.risk.exposure_pct.toFixed(1)}%`}
          hint={`${paper.positions.length} 个活跃持仓`}
          tone={exposureUsage > 70 ? 'warning' : 'neutral'}
          icon={<Layers3 size={16} />}
        />
        <MetricCard
          label="单笔风险预算"
          value={formatCurrency(maxRiskPerTrade)}
          hint={`权益的 ${settings.trading.risk_per_trade_pct.toFixed(2)}%`}
          tone="accent"
          icon={<Percent size={16} />}
        />
      </div>

      <div className="risk-grid">
        <Card>
          <PanelHeader
            eyebrow="额度消耗"
            title="风险预算仪表"
            subtitle="各闸门当前消耗与上限的比例"
          />
          <div className="gauge-grid">
            <RingGauge
              value={dailyUsage}
              label="日亏损预算"
              detail={`${formatCurrency(dailyLoss)} / ${formatCurrency(dailyLimitAmount)}`}
              tone={dailyUsage > 75 ? 'negative' : dailyUsage > 45 ? 'warning' : 'positive'}
            />
            <RingGauge
              value={drawdownUsage}
              label="回撤预算"
              detail={`${paper.risk.drawdown_pct.toFixed(2)}% / ${settings.trading.max_drawdown_pct.toFixed(1)}%`}
              tone={drawdownUsage > 75 ? 'negative' : drawdownUsage > 45 ? 'warning' : 'positive'}
            />
            <RingGauge
              value={exposureUsage}
              label="保证金敞口"
              detail="账户层总杠杆敞口估算"
              tone={exposureUsage > 75 ? 'negative' : exposureUsage > 45 ? 'warning' : 'accent'}
            />
            <RingGauge
              value={positionUsage}
              label="持仓席位"
              detail={`${paper.positions.length} / ${settings.trading.max_open_positions} 个持仓`}
              tone={positionUsage > 75 ? 'warning' : 'accent'}
            />
          </div>
          <div className="gauge-footnote">
            <Gauge size={14} />
            建议将任意风险闸门长期控制在 60% 以下，以保留应对跳空与相关性冲击的缓冲。
          </div>
        </Card>

        <Card>
          <PanelHeader
            eyebrow="实盘诊断"
            title="风控诊断"
            subtitle="新订单进入撮合前的实时检查结果"
            actions={<Badge tone={paper.risk.kill_switch ? 'negative' : 'positive'} dot>{paper.risk.kill_switch ? '阻断' : '可交易'}</Badge>}
          />
          <div className="diagnostic-list">
            {diagnostics.map((item) => (
              <div className={`diagnostic-row ${item.ok ? 'ok' : 'fail'}`} key={item.title}>
                <div className="diagnostic-icon">
                  {item.ok ? <CheckCircle2 size={17} /> : <AlertOctagon size={17} />}
                </div>
                <div className="diagnostic-copy">
                  <div>
                    <strong>{item.title}</strong>
                    <Badge tone={item.ok ? 'positive' : 'negative'}>{item.status}</Badge>
                  </div>
                  <p>{item.detail}</p>
                  <ProgressBar
                    value={Math.min(100, item.value)}
                    tone={item.ok ? (item.value > 60 ? 'warning' : 'positive') : 'negative'}
                  />
                </div>
              </div>
            ))}
          </div>
        </Card>
      </div>

      <Card>
        <PanelHeader
          eyebrow="风险策略"
          title="全局风控策略"
          subtitle="由配置文件与设置中心共同管理，模拟盘和回测共用同一规则源"
        />
        <div className="policy-grid">
          <div className="policy-item">
            <span className="policy-icon"><Percent size={16} /></span>
            <div>
              <span>单笔交易风险</span>
              <strong>{settings.trading.risk_per_trade_pct.toFixed(2)}%</strong>
              <p>按入场价与止损价距离反推名义仓位。</p>
            </div>
          </div>
          <div className="policy-item">
            <span className="policy-icon"><Gauge size={16} /></span>
            <div>
              <span>最大杠杆</span>
              <strong>{settings.trading.max_leverage.toFixed(1)}x</strong>
              <p>保证金占用不足时自动降低仓位。</p>
            </div>
          </div>
          <div className="policy-item">
            <span className="policy-icon"><TrendingDown size={16} /></span>
            <div>
              <span>最大回撤上限</span>
              <strong>{settings.trading.max_drawdown_pct.toFixed(1)}%</strong>
              <p>从峰值权益回撤越线后触发熔断。</p>
            </div>
          </div>
          <div className="policy-item">
            <span className="policy-icon"><CircleDollarSign size={16} /></span>
            <div>
              <span>单日亏损上限</span>
              <strong>{settings.trading.daily_loss_limit_pct.toFixed(1)}%</strong>
              <p>每日权益低点触发后暂停新开仓。</p>
            </div>
          </div>
          <div className="policy-item">
            <span className="policy-icon"><Layers3 size={16} /></span>
            <div>
              <span>最大同时持仓</span>
              <strong>{settings.trading.max_open_positions} 个</strong>
              <p>控制跨标的与跨策略的方向性集中度。</p>
            </div>
          </div>
          <div className="policy-item">
            <span className="policy-icon"><Activity size={16} /></span>
            <div>
              <span>执行成本模型</span>
              <strong>{settings.execution.fee_bps} + {settings.execution.slippage_bps} 基点</strong>
              <p>手续费与滑点单边计入，资金费率按持仓周期计提。</p>
            </div>
          </div>
        </div>
      </Card>
    </div>
  );
}
