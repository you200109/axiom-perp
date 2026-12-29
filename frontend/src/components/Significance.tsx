import { ShieldAlert, ShieldCheck } from 'lucide-react';
import type { SignificanceReport } from '../types';
import { formatSigned, significanceMetricLabel } from '../format';
import { Badge, Card, PanelHeader } from './Ui';

function fixed(value: number | undefined, digits = 3): string {
  return typeof value === 'number' && Number.isFinite(value) ? value.toFixed(digits) : '—';
}

function signed(value: number | undefined, digits = 3): string {
  return typeof value === 'number' && Number.isFinite(value) ? formatSigned(value, digits) : '—';
}

export function SignificanceCard({
  report,
  title = '显著性检验',
  eyebrow = '统计显著性闸门',
}: {
  report?: SignificanceReport;
  title?: string;
  eyebrow?: string;
}) {
  const result = report?.result;
  if (!result) return null;
  const passed = Boolean(result.passed);
  const metric = result.metric ?? 'avg_r';
  const metricLabel = significanceMetricLabel(metric);
  return (
    <Card className={`significance-card ${passed ? 'is-passed' : 'is-failed'}`}>
      <PanelHeader
        eyebrow={eyebrow}
        title={title}
        subtitle={report?.baseline ?? '随机入场对照 · 同一成本、风险与出场模型'}
        actions={
          <Badge tone={passed ? 'positive' : 'warning'} dot>
            {passed ? '通过显著性闸门' : '未通过显著性闸门'}
          </Badge>
        }
      />
      <div className="significance-verdict">
        <div className={`significance-icon ${passed ? 'tone-positive' : 'tone-warning'}`}>
          {passed ? <ShieldCheck size={18} /> : <ShieldAlert size={18} />}
        </div>
        <div>
          <strong>{result.verdict}</strong>
          {result.detail && <p>{result.detail}</p>}
        </div>
      </div>
      <div className="significance-grid">
        <div>
          <span>p 值</span>
          <strong className={passed ? 'tone-positive' : 'tone-warning'}>{fixed(result.p_value, 4)}</strong>
        </div>
        <div>
          <span>随机对照百分位</span>
          <strong>{fixed(result.percentile, 1)}%</strong>
        </div>
        <div>
          <span>观测值 · {metricLabel}</span>
          <strong>{signed(result.observed)}</strong>
        </div>
        <div>
          <span>随机对照均值 · {metricLabel}</span>
          <strong>{signed(result.null_mean)}</strong>
        </div>
        <div>
          <span>Z 分数</span>
          <strong>{signed(result.z_score, 2)}</strong>
        </div>
        <div>
          <span>随机试验次数</span>
          <strong>{result.trials ?? '—'}</strong>
        </div>
      </div>
      <p className="significance-caveat">
        闸门检验的是「是否显著优于同成本、同风险约束下的随机入场」。通过检验只说明该样本内存在统计优势，
        不保证未来收益；上线前仍需样本外与模拟盘复核。
      </p>
    </Card>
  );
}
