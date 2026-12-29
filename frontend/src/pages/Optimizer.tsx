import { useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowRight,
  Cpu,
  Gauge,
  Play,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Target,
  TrendingUp,
} from 'lucide-react';
import { api } from '../api';
import {
  dataSourceLabel,
  errorMessage,
  formatPct,
  formatSignedPct,
  parameterLabel,
  pnlTone,
} from '../format';
import type { Metrics, OptimizerResult } from '../types';
import {
  Badge,
  Button,
  Card,
  EmptyState,
  ErrorPanel,
  MetricCard,
  PanelHeader,
  ProgressBar,
  SkeletonBlock,
} from '../components/Ui';
import { SignificanceCard } from '../components/Significance';

interface OptimizerProps {
  symbol: string;
  timeframe: string;
}

function paramsLabel(key: string): string {
  return parameterLabel(key);
}

function paramsValue(key: string, value: number): string {
  if (key.includes('pct') || key === 'risk_per_trade_pct') return `${value}%`;
  if (key.includes('ote')) return value.toFixed(3);
  return Number.isInteger(value) ? String(value) : value.toFixed(2);
}

export function Optimizer({ symbol, timeframe }: OptimizerProps) {
  const [limit, setLimit] = useState(1500);
  const [trials, setTrials] = useState(24);
  const [result, setResult] = useState<OptimizerResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const requestRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    setResult(null);
    setError(null);
  }, [symbol, timeframe]);

  useEffect(() => {
    if (!result || result.status === 'done' || result.status === 'failed') return undefined;
    let cancelled = false;
    const timer = window.setInterval(() => {
      api
        .optimizationStatus(result.id)
        .then((next) => {
          if (cancelled) return;
          setResult(next);
          if (next.status === 'failed') setError(next.error ?? '优化任务失败');
        })
        .catch(() => {
          // A synchronous backend has no status route; keep the original response.
        });
    }, 2000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [result]);

  const runOptimization = () => {
    setLoading(true);
    setError(null);
    const requestId = requestRef.current + 1;
    requestRef.current = requestId;
    api
      .optimize({ symbol, timeframe, limit, trials })
      .then((next) => {
        if (!mountedRef.current || requestId !== requestRef.current) return;
        setResult(next);
        if (next.status === 'failed') setError(next.error ?? '优化任务失败');
      })
      .catch((reason: unknown) => {
        if (mountedRef.current && requestId === requestRef.current) setError(errorMessage(reason));
      })
      .finally(() => {
        if (mountedRef.current && requestId === requestRef.current) setLoading(false);
      });
  };

  const best = result?.best ?? null;
  const ranked = result?.results ? [...result.results].sort((a, b) => b.score - a.score) : [];
  const bestMetrics: Metrics | null = best?.metrics ?? null;
  const isRunning = result?.status === 'queued' || result?.status === 'running';

  return (
    <div className="page">
      <div className="page-heading">
        <div>
          <div className="eyebrow">参数演化</div>
          <h1>自动优化</h1>
          <p>随机搜索策略参数空间 · 以回撤惩罚后的稳健分数排序</p>
        </div>
        {result && (
          <div className="heading-tags">
            <Badge tone={result.status === 'done' ? 'positive' : result.status === 'failed' ? 'negative' : 'warning'} dot>
              {result.status === 'done' ? '优化完成' : result.status === 'failed' ? '优化失败' : '计算中'}
            </Badge>
            {result.data_source && <Badge tone="info">{dataSourceLabel(result.data_source)}</Badge>}
          </div>
        )}
      </div>

      <div className="optimizer-layout">
        <Card className="optimizer-control">
          <PanelHeader
            eyebrow="搜索空间"
            title="搜索配置"
            subtitle="以当前标的与周期生成候选参数组合"
          />
          <div className="form-stack">
            <div className="field-block">
              <span className="control-label">研究标的</span>
              <div className="control-readonly wide">
                <Cpu size={15} />
                <strong>{symbol}</strong>
                <span>{timeframe}</span>
              </div>
            </div>
            <div className="field-block">
              <span className="control-label">回测样本</span>
              <div className="segmented full" role="group" aria-label="优化回测样本数量">
                {[800, 1200, 1500, 2000].map((value) => (
                  <button
                    type="button"
                    key={value}
                    className={limit === value ? 'active' : ''}
                    aria-pressed={limit === value}
                    onClick={() => setLimit(value)}
                    disabled={loading}
                  >
                    {value}
                  </button>
                ))}
              </div>
            </div>
            <div className="field-block">
              <span className="control-label">候选参数组</span>
              <div className="trial-grid" role="group" aria-label="候选参数组数量">
                {[12, 24, 40, 60].map((value) => (
                  <button
                    type="button"
                    key={value}
                    className={trials === value ? 'active' : ''}
                    aria-pressed={trials === value}
                    onClick={() => setTrials(value)}
                    disabled={loading}
                  >
                    <strong>{value}</strong>
                    <span>组</span>
                  </button>
                ))}
              </div>
            </div>
          </div>

          <div className="search-dimensions">
            <span><SlidersHorizontal size={13} />最低置信度</span>
            <span><SlidersHorizontal size={13} />最低盈亏比</span>
            <span><SlidersHorizontal size={13} />单笔风险</span>
            <span><SlidersHorizontal size={13} />黄金回撤区间</span>
          </div>

          <Button variant="primary" className="full-width" onClick={runOptimization} loading={loading || isRunning}>
            <Play size={14} fill="currentColor" />
            {loading || isRunning ? '正在评估候选参数…' : '启动自动优化'}
          </Button>
          <p className="form-hint">
            每个候选均运行完整事件驱动回测；任务会在后端记录并生成可复现的优化编号。
          </p>
        </Card>

        <div className="optimizer-content">
          {error && <ErrorPanel message={error} onRetry={runOptimization} title="优化任务未完成" />}

          {loading && !result && (
            <Card>
              <div className="optimizer-loading">
                <div className="optimizer-loader-icon"><Cpu size={26} /></div>
                <h3>正在搜索参数空间</h3>
                <p>系统正在逐一回测 {trials} 组候选参数，并计算收益、回撤与稳健性分数。</p>
                <SkeletonBlock height={14} />
                <SkeletonBlock height={140} />
                <SkeletonBlock height={240} />
              </div>
            </Card>
          )}

          {!loading && !result && !error && (
            <Card className="optimizer-empty">
              <EmptyState
                icon={<Sparkles size={23} />}
                title="尚未开始参数优化"
                description="选择搜索规模与样本长度，系统将自动完成参数采样、逐组回测、稳健评分与排名。"
                action={<Button variant="primary" onClick={runOptimization}>启动自动优化</Button>}
              />
              <div className="optimizer-flow">
                <div>
                  <span>01</span>
                  <Target size={18} />
                  <strong>候选采样</strong>
                  <p>围绕置信度、盈亏比、风险预算与黄金回撤区间生成参数组合。</p>
                </div>
                <ArrowRight size={16} />
                <div>
                  <span>02</span>
                  <Gauge size={18} />
                  <strong>事件回测</strong>
                  <p>使用同一份行情数据评估收益、回撤、交易频率与尾部风险。</p>
                </div>
                <ArrowRight size={16} />
                <div>
                  <span>03</span>
                  <ShieldCheck size={18} />
                  <strong>稳健排序</strong>
                  <p>对高回撤、交易过少和过拟合倾向施加惩罚后输出最优候选。</p>
                </div>
              </div>
            </Card>
          )}

          {result && isRunning && (
            <Card>
              <div className="optimizer-loading compact">
                <div className="optimizer-loader-icon"><Cpu size={24} /></div>
                <h3>优化任务正在运行</h3>
                <p>任务 ID：{result.id}</p>
                <ProgressBar
                  value={Math.round((result.progress ?? 0) * (result.progress <= 1 ? 100 : 1))}
                  tone="accent"
                  label="参数评估进度"
                  valueLabel={`${Math.round((result.progress ?? 0) * (result.progress <= 1 ? 100 : 1))}%`}
                />
              </div>
            </Card>
          )}

          {result && result.status === 'done' && !best && (
            <EmptyState
              title="没有通过闸门的候选"
              description={
                result.note ??
                '优化任务完成，但没有候选同时通过样本外验证、随机对照显著性检验与参数稳健性约束。'
              }
            />
          )}

          {result && best && bestMetrics && (
            <>
              <Card className="best-params-card">
                <div className="best-banner">
                  <div className="best-icon"><Sparkles size={21} /></div>
                  <div>
                    <div className="eyebrow">最优候选</div>
                    <h2>最优参数组合</h2>
                    <p>在 {trials} 组候选中综合收益、回撤与交易稳定性排名第一</p>
                  </div>
                  <div className="best-score">
                    <span>稳健评分</span>
                    <strong>{best.score.toFixed(2)}</strong>
                  </div>
                </div>
                <div className="param-chips">
                  {Object.entries(best.params).map(([key, value]) => (
                    <div key={key}>
                      <span>{paramsLabel(key)}</span>
                      <strong>{paramsValue(key, value)}</strong>
                    </div>
                  ))}
                </div>
                <div className="metrics-grid optimizer-metrics">
                  <MetricCard
                    label="样本总收益"
                    value={formatSignedPct(bestMetrics.total_return_pct)}
                    tone={pnlTone(bestMetrics.total_return_pct)}
                    icon={<TrendingUp size={15} />}
                  />
                  <MetricCard
                    label="最大回撤"
                    value={`-${Math.abs(bestMetrics.max_drawdown_pct).toFixed(2)}%`}
                    tone="warning"
                  />
                  <MetricCard
                    label="夏普比率"
                    value={bestMetrics.sharpe.toFixed(2)}
                    tone={bestMetrics.sharpe > 1 ? 'positive' : 'neutral'}
                  />
                  <MetricCard
                    label="胜率 / 交易"
                    value={`${bestMetrics.win_rate_pct.toFixed(1)}%`}
                    hint={`${bestMetrics.trades} 笔 · 盈亏因子 ${bestMetrics.profit_factor.toFixed(2)}`}
                    tone="neutral"
                  />
                </div>
              </Card>

              <SignificanceCard
                report={best.significance}
                title="样本外显著性闸门"
                eyebrow="样本外门槛"
              />

              <div className="overfit-warning">
                <AlertTriangle size={16} />
                <div>
                  <strong>防止过拟合</strong>
                  <p>
                    排名来自同一段历史样本，不等同于未来表现。建议将最优参数用于独立样本外区间、不同交易标的及模拟盘验证，并优先选择参数邻域表现稳定的组合。
                  </p>
                </div>
              </div>

              <Card className="table-card">
                <PanelHeader
                  eyebrow="候选排名"
                  title="候选参数排行"
                  subtitle={`共 ${ranked.length} 组 · 按稳健评分降序`}
                  actions={<Badge tone="neutral">任务编号 {result.id.slice(0, 8)}</Badge>}
                />
                {ranked.length === 0 ? (
                  <EmptyState title="暂无排名数据" />
                ) : (
                  <div className="table-scroll">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>排名</th>
                          <th>参数组合</th>
                          <th className="num">评分</th>
                          <th className="num">总收益</th>
                          <th className="num">最大回撤</th>
                          <th className="num">夏普比率</th>
                          <th className="num">胜率</th>
                          <th className="num">交易数</th>
                        </tr>
                      </thead>
                      <tbody>
                        {ranked.slice(0, 20).map((candidate, index) => (
                          <tr key={`${candidate.score}-${index}`} className={index === 0 ? 'best-row' : ''}>
                            <td>
                              <span className={`rank-pill ${index < 3 ? 'top' : ''}`}>{index + 1}</span>
                            </td>
                            <td>
                              <div className="params-inline">
                                {Object.entries(candidate.params).map(([key, value]) => (
                                  <span key={key}>{paramsLabel(key)} <b>{paramsValue(key, value)}</b></span>
                                ))}
                              </div>
                            </td>
                            <td className="num"><b>{candidate.score.toFixed(2)}</b></td>
                            <td className={`num tone-${pnlTone(candidate.metrics.total_return_pct)}`}>
                              {formatSignedPct(candidate.metrics.total_return_pct)}
                            </td>
                            <td className="num">-{Math.abs(candidate.metrics.max_drawdown_pct).toFixed(2)}%</td>
                            <td className={`num tone-${pnlTone(candidate.metrics.sharpe)}`}>{candidate.metrics.sharpe.toFixed(2)}</td>
                            <td className="num">{formatPct(candidate.metrics.win_rate_pct, 1)}</td>
                            <td className="num">{candidate.metrics.trades}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </Card>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
