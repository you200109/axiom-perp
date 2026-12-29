import { useEffect, useMemo, useRef, useState } from 'react';
import {
  Activity,
  AlertOctagon,
  BarChart3,
  ChevronDown,
  FlaskConical,
  Percent,
  Play,
  Scale,
  TrendingDown,
  TrendingUp,
  Wallet,
} from 'lucide-react';
import { api } from '../api';
import {
  errorMessage,
  dataSourceLabel,
  formatCurrency,
  formatDateTime,
  formatPrice,
  formatSigned,
  formatSignedPct,
  exitReasonLabel,
  pnlTone,
  strategyLabel,
  strategyShort,
} from '../format';
import type { BacktestResult, BacktestTrade } from '../types';
import { DrawdownChart, EquityChart } from '../components/Charts';
import { SignificanceCard } from '../components/Significance';
import {
  Badge,
  Button,
  Card,
  EmptyState,
  ErrorPanel,
  MetricCard,
  PanelHeader,
  SkeletonBlock,
} from '../components/Ui';

interface BacktestProps {
  symbol: string;
  timeframe: string;
  refreshToken: number;
}

function StrategyBreakdown({ trades }: { trades: BacktestTrade[] }) {
  const groups = useMemo(() => {
    const map = new Map<string, { trades: number; wins: number; pnl: number; r: number }>();
    trades.forEach((trade) => {
      const key = trade.strategy || 'other';
      const item = map.get(key) ?? { trades: 0, wins: 0, pnl: 0, r: 0 };
      item.trades += 1;
      item.wins += trade.pnl > 0 ? 1 : 0;
      item.pnl += trade.pnl;
      item.r += trade.r_multiple;
      map.set(key, item);
    });
    return Array.from(map.entries()).sort((a, b) => b[1].pnl - a[1].pnl);
  }, [trades]);

  const peak = Math.max(1, ...groups.map(([, item]) => Math.abs(item.pnl)));

  if (groups.length === 0) return <EmptyState title="暂无策略分布" description="本次回测没有成交记录。" />;

  return (
    <div className="strategy-breakdown">
      {groups.map(([strategy, item]) => (
        <div className="strategy-row" key={strategy}>
          <div className="strategy-row-head">
            <div>
              <Badge tone="accent">{strategyShort(strategy)}</Badge>
              <span>{strategyLabel(strategy)}</span>
            </div>
            <b className={`tone-${pnlTone(item.pnl)}`}>{formatSigned(item.pnl, 2)} USDT</b>
          </div>
          <div className="strategy-row-meta">
            <span>{item.trades} 笔</span>
            <span>胜率 {(item.wins / item.trades * 100).toFixed(1)}%</span>
            <span>平均 R {formatSigned(item.r / item.trades, 2)}</span>
          </div>
          <div className="strategy-bar-track" aria-hidden="true">
            <span
              className={item.pnl >= 0 ? 'strategy-bar positive' : 'strategy-bar negative'}
              style={{ width: `${Math.max(4, (Math.abs(item.pnl) / peak) * 100)}%` }}
            />
          </div>
        </div>
      ))}
    </div>
  );
}

export function Backtest({ symbol, timeframe, refreshToken }: BacktestProps) {
  const [limit, setLimit] = useState(1500);
  const [configOpen, setConfigOpen] = useState(false);
  const [configText, setConfigText] = useState('{}');
  const [result, setResult] = useState<BacktestResult | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const requestRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    const requestId = requestRef.current + 1;
    requestRef.current = requestId;
    setLoading(true);
    setError(null);
    setFormError(null);
    api
      .backtest({ symbol, timeframe, limit, config: {} })
      .then((next) => {
        if (mountedRef.current && requestId === requestRef.current) setResult(next);
      })
      .catch((reason: unknown) => {
        if (mountedRef.current && requestId === requestRef.current) setError(errorMessage(reason));
      })
      .finally(() => {
        if (mountedRef.current && requestId === requestRef.current) setLoading(false);
      });
    return () => {
      requestRef.current += 1;
    };
    // limit is intentionally read at trigger time; changing it requires an explicit run.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [symbol, timeframe, refreshToken]);

  const runBacktest = () => {
    let config: Record<string, unknown> = {};
    if (configText.trim()) {
      try {
        const parsed: unknown = JSON.parse(configText);
        if (parsed == null || typeof parsed !== 'object' || Array.isArray(parsed)) {
          throw new Error('配置必须是 JSON 对象');
        }
        config = parsed as Record<string, unknown>;
      } catch (reason) {
        setFormError(`配置 JSON 无法解析：${errorMessage(reason)}`);
        return;
      }
    }
    setFormError(null);
    setLoading(true);
    setError(null);
    const requestId = requestRef.current + 1;
    requestRef.current = requestId;
    api
      .backtest({ symbol, timeframe, limit, config })
      .then((next) => {
        if (mountedRef.current && requestId === requestRef.current) setResult(next);
      })
      .catch((reason: unknown) => {
        if (mountedRef.current && requestId === requestRef.current) setError(errorMessage(reason));
      })
      .finally(() => {
        if (mountedRef.current && requestId === requestRef.current) setLoading(false);
      });
  };

  const startingEquity = result
    ? Number(result.settings.starting_equity ?? result.metrics.starting_equity)
    : NaN;
  const sampleLimit = result ? Number(result.settings.limit) : NaN;

  return (
    <div className="page">
      <div className="page-heading">
        <div>
          <div className="eyebrow">策略研究</div>
          <h1>策略回测</h1>
          <p>逐 K 线事件驱动 · 下一根开盘成交 · 手续费、滑点与资金费率计入</p>
        </div>
        {result && (
          <div className="heading-tags">
            <Badge tone={result.data_source === 'synthetic' ? 'warning' : 'info'} dot>
              {result.data_source === 'synthetic' ? '合成数据' : `数据源 ${dataSourceLabel(result.data_source)}`}
            </Badge>
            <Badge tone="neutral">{result.timeframe} · {result.symbol}</Badge>
          </div>
        )}
      </div>

      <Card className="control-card">
        <div className="backtest-controls">
          <div className="control-group">
            <span className="control-label">研究标的</span>
            <div className="control-readonly">
              <BarChart3 size={15} />
              <strong>{symbol}</strong>
              <span>{timeframe}</span>
            </div>
          </div>
          <div className="control-group">
            <span className="control-label">K 线样本</span>
            <div className="segmented" role="group" aria-label="回测K线样本数量">
              {[600, 1000, 1500, 2500].map((value) => (
                <button
                  type="button"
                  key={value}
                  className={limit === value ? 'active' : ''}
                  aria-pressed={limit === value}
                  onClick={() => setLimit(value)}
                >
                  {value}
                </button>
              ))}
            </div>
          </div>
          <div className="control-grow" />
          <Button variant="primary" onClick={runBacktest} loading={loading}>
            <Play size={14} fill="currentColor" />
            运行回测
          </Button>
        </div>
        <button
          type="button"
          className="config-disclosure"
          onClick={() => setConfigOpen((value) => !value)}
          aria-expanded={configOpen}
        >
          <FlaskConical size={14} />
          高级策略参数（JSON）
          <ChevronDown size={14} className={configOpen ? 'rotate' : ''} />
        </button>
        {configOpen && (
          <div className="config-editor">
            <textarea
              value={configText}
              onChange={(event) => setConfigText(event.target.value)}
              spellCheck={false}
              aria-label="高级策略参数 JSON"
              placeholder='例如 {"min_confidence": 72, "min_rr": 2.0, "risk_per_trade_pct": 1.0}'
            />
            <p>留空则使用系统默认参数；非法或不存在的字段会被安全校验拦截或忽略。</p>
          </div>
        )}
        {formError && <div className="inline-warning error">{formError}</div>}
      </Card>

      {error && !result && <ErrorPanel message={error} onRetry={runBacktest} title="回测任务失败" />}
      {error && result && (
        <div className="inline-warning error">
          <AlertOctagon size={15} />
          本次重跑失败，保留上一次结果：{error}
          <button type="button" onClick={runBacktest}>重试</button>
        </div>
      )}

      {!result && loading && (
        <div className="backtest-skeleton">
          <div className="stats-grid">
            {Array.from({ length: 8 }).map((_, index) => (
              <SkeletonBlock key={index} height={102} />
            ))}
          </div>
          <SkeletonBlock height={380} />
        </div>
      )}

      {result && (
        <div className={`backtest-output ${loading ? 'is-refreshing' : ''}`}>
          <div className="metrics-grid">
            <MetricCard
              label="总收益率"
              value={formatSignedPct(result.metrics.total_return_pct)}
              hint={`期末权益 ${formatCurrency(result.metrics.final_equity)}`}
              tone={pnlTone(result.metrics.total_return_pct)}
              icon={<TrendingUp size={15} />}
            />
            <MetricCard
              label="最大回撤"
              value={`-${Math.abs(result.metrics.max_drawdown_pct).toFixed(2)}%`}
              hint={`卡玛比率 ${result.metrics.calmar.toFixed(2)}`}
              tone={result.metrics.max_drawdown_pct > 15 ? 'warning' : 'neutral'}
              icon={<TrendingDown size={15} />}
            />
            <MetricCard
              label="夏普比率"
              value={result.metrics.sharpe.toFixed(2)}
              hint={`索提诺比率 ${result.metrics.sortino.toFixed(2)}`}
              tone={result.metrics.sharpe > 1 ? 'positive' : result.metrics.sharpe < 0 ? 'negative' : 'neutral'}
              icon={<Activity size={15} />}
            />
            <MetricCard
              label="盈亏因子"
              value={result.metrics.profit_factor.toFixed(2)}
              hint={`${result.metrics.trades} 笔交易`}
              tone={result.metrics.profit_factor > 1.2 ? 'positive' : result.metrics.profit_factor < 1 ? 'negative' : 'neutral'}
              icon={<Scale size={15} />}
            />
            <MetricCard
              label="胜率"
              value={`${result.metrics.win_rate_pct.toFixed(1)}%`}
              hint="按已平仓交易统计"
              tone={result.metrics.win_rate_pct >= 50 ? 'positive' : 'neutral'}
              icon={<Percent size={15} />}
            />
            <MetricCard
              label="平均 R 倍数"
              value={`${formatSigned(result.metrics.avg_r)} R`}
              hint={`期望值 ${formatSigned(result.metrics.expectancy)} USDT`}
              tone={pnlTone(result.metrics.avg_r)}
              icon={<Activity size={15} />}
            />
            <MetricCard
              label="期末权益"
              value={formatCurrency(result.metrics.final_equity)}
              hint={`起始 ${formatCurrency(startingEquity)}`}
              tone={pnlTone(result.metrics.final_equity - (Number.isFinite(startingEquity) ? startingEquity : result.metrics.final_equity))}
              icon={<Wallet size={15} />}
            />
            <MetricCard
              label="交易频率"
              value={`${result.metrics.trades} 笔`}
              hint={
                Number.isFinite(sampleLimit)
                  ? `样本 ${sampleLimit} 根 K 线 · 平均 ${result.metrics.trades > 0 ? (sampleLimit / result.metrics.trades).toFixed(1) : '—'} 根 / 笔`
                  : `样本内共 ${result.metrics.trades} 笔交易`
              }
              tone="neutral"
              icon={<FlaskConical size={15} />}
            />
          </div>

          <SignificanceCard report={result.significance} title="随机对照显著性检验" />

          <div className="performance-grid">
            <Card>
              <PanelHeader
                eyebrow="权益曲线"
                title="权益曲线"
                subtitle="策略复利净值与标的买入持有基准"
                actions={<Badge tone={result.metrics.total_return_pct >= 0 ? 'positive' : 'negative'}>{formatSignedPct(result.metrics.total_return_pct)}</Badge>}
              />
              <EquityChart result={result} />
            </Card>
            <div className="performance-side">
              <Card>
                <PanelHeader eyebrow="风险剖面" title="回撤剖面" />
                <DrawdownChart result={result} />
              </Card>
              <Card>
                <PanelHeader eyebrow="策略贡献" title="策略族贡献" />
                <StrategyBreakdown trades={result.trades} />
              </Card>
            </div>
          </div>

          <Card className="table-card">
            <PanelHeader
              eyebrow="交易明细"
              title="逐笔成交"
              subtitle={`共 ${result.trades.length} 笔 · 按平仓时间展示最近 100 笔`}
              actions={<Badge tone="neutral">回测编号 {result.id.slice(0, 8)}</Badge>}
            />
            {result.trades.length === 0 ? (
              <EmptyState
                icon={<FlaskConical size={22} />}
                title="样本内未产生交易"
                description="可降低最低置信度或增加 K 线样本数后重新运行。"
              />
            ) : (
              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>方向</th>
                      <th>策略</th>
                      <th>开仓时间</th>
                      <th>平仓时间</th>
                      <th className="num">入场价</th>
                      <th className="num">出场价</th>
                      <th className="num">净盈亏</th>
                      <th className="num">R 倍数</th>
                      <th>退出原因</th>
                    </tr>
                  </thead>
                  <tbody>
                    {result.trades.slice(-100).reverse().map((trade) => (
                      <tr key={trade.id}>
                        <td>
                          <Badge tone={trade.side === 'long' ? 'positive' : 'negative'}>
                            {trade.side === 'long' ? '做多' : '做空'}
                          </Badge>
                        </td>
                        <td><span className="strategy-tag">{strategyShort(trade.strategy)}</span></td>
                        <td>{formatDateTime(trade.entry_time)}</td>
                        <td>{formatDateTime(trade.exit_time)}</td>
                        <td className="num">{formatPrice(trade.entry)}</td>
                        <td className="num">{formatPrice(trade.exit)}</td>
                        <td className={`num tone-${pnlTone(trade.pnl)}`}>{formatSigned(trade.pnl)}</td>
                        <td className={`num tone-${pnlTone(trade.r_multiple)}`}>{formatSigned(trade.r_multiple)} R</td>
                        <td><span className="exit-reason">{exitReasonLabel(trade.exit_reason)}</span></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </Card>

          <div className="backtest-note">
            <FlaskConical size={14} />
            <span>
              回测为研究近似：按收盘确认信号、下一根开盘成交，同一 K 线同时触及止损与止盈时按止损优先。
              历史表现不代表未来收益，实盘前必须完成多周期样本外与模拟盘验证。
            </span>
          </div>
        </div>
      )}
    </div>
  );
}
