import React from 'react';
import { CheckCircle2, AlertTriangle, ShieldAlert, Stethoscope } from 'lucide-react';

const LIMB_META = {
  LF: { label: 'Mano Izquierda', region: 'front', side: 'izquierdo' },
  RF: { label: 'Mano Derecha', region: 'front', side: 'derecho' },
  LH: { label: 'Pata Izquierda', region: 'hind', side: 'izquierdo' },
  RH: { label: 'Pata Derecha', region: 'hind', side: 'derecho' },
};

function inferLimbCode(region, sym, limbs) {
  const pair = region === 'front' ? ['LF', 'RF'] : ['LH', 'RH'];
  const excLeft = Number(sym?.limb_vertical_excursion_mm?.[pair[0]]);
  const excRight = Number(sym?.limb_vertical_excursion_mm?.[pair[1]]);
  if (Number.isFinite(excLeft) && Number.isFinite(excRight) && excLeft !== excRight) {
    return excLeft < excRight ? pair[0] : pair[1];
  }
  const stLeft = Number(limbs?.[pair[0]]?.stance_ms);
  const stRight = Number(limbs?.[pair[1]]?.stance_ms);
  if (Number.isFinite(stLeft) && Number.isFinite(stRight) && stLeft !== stRight) {
    return stLeft < stRight ? pair[0] : pair[1];
  }
  return pair[0];
}

function getMetricTag(valMm, isDominant) {
  if (valMm < 6) {
    return { label: 'Normal', hex: '#10B981' };
  }
  if (isDominant) {
    return { label: 'Predominante', hex: valMm > 12 ? '#EF4444' : '#F59E0B' };
  }
  return { label: 'Alterado', hex: valMm > 12 ? '#EF4444' : '#F59E0B' };
}

/**
 * LamenessEstimateCard:
 * Renders an orientative AAEP-style estimated lameness diagnosis (Grade 0-4/5)
 * with explicit Impact (ΔYmin) vs. Push-off / Impulso (ΔYmax) classification.
 */
export default function LamenessEstimateCard({
  symmetryReport,
  limbs = {},
  compact = false,
}) {
  const sym = symmetryReport || {};

  const foreImpact = Number(sym.fore_impact_asym_mm ?? sym.head_nod_mm) || 0;
  const forePushoff = Number(sym.fore_pushoff_asym_mm) || 0;
  const foreAsymPct = Number(sym.anterior_asymmetry_pct) || 0;

  const hindImpact = Number(sym.hind_impact_asym_mm ?? sym.pelvic_drop_mm) || 0;
  const hindPushoff = Number(sym.hind_pushoff_asym_mm ?? sym.pelvic_hike_mm) || 0;
  const hindAsymPct = Number(sym.posterior_asymmetry_pct) || 0;

  const affectedUpper =
    typeof sym.affected_limb === 'string' ? sym.affected_limb.toUpperCase() : '';
  const explicitLimb = LIMB_META[affectedUpper] ? affectedUpper : null;

  const hindPeak = Math.max(hindImpact, hindPushoff);
  const forePeak = Math.max(foreImpact, forePushoff);

  let primaryRegion = 'hind';
  if (explicitLimb) {
    primaryRegion = LIMB_META[explicitLimb].region;
  } else if (forePeak !== hindPeak) {
    primaryRegion = forePeak > hindPeak ? 'front' : 'hind';
  } else {
    primaryRegion = foreAsymPct > hindAsymPct ? 'front' : 'hind';
  }

  const impactMm = primaryRegion === 'front' ? foreImpact : hindImpact;
  const pushoffMm = primaryRegion === 'front' ? forePushoff : hindPushoff;
  const asymPct = primaryRegion === 'front' ? foreAsymPct : hindAsymPct;
  const peakMm = Math.max(impactMm, pushoffMm);

  let grade = 0;
  let gradeLabel = 'Sin cojera aparente';
  let statusColor = '#10B981';

  if (peakMm < 6 && asymPct <= 10) {
    grade = 0;
    gradeLabel = 'Sin cojera aparente';
    statusColor = '#10B981';
  } else if (peakMm < 10 && asymPct <= 13) {
    grade = 1;
    gradeLabel = 'Cojera muy leve / subclínica';
    statusColor = '#F59E0B';
  } else if (peakMm < 16 && asymPct <= 18) {
    grade = 2;
    gradeLabel = 'Cojera leve estimada';
    statusColor = '#F59E0B';
  } else if (peakMm < 26 && asymPct <= 28) {
    grade = 3;
    gradeLabel = 'Cojera moderada estimada';
    statusColor = '#EF4444';
  } else {
    grade = 4;
    gradeLabel = 'Cojera marcada estimada';
    statusColor = '#DC2626';
  }

  const primaryLimbCode =
    grade > 0
      ? explicitLimb || inferLimbCode(primaryRegion, sym, limbs)
      : null;
  const primaryLimbInfo = primaryLimbCode ? LIMB_META[primaryLimbCode] : null;
  const regionPhrase =
    primaryRegion === 'front' ? 'tercio anterior' : 'tercio posterior';

  let phaseType = 'Equilibrada';
  let phaseBadge = 'Sin descarga';
  let explanation = '';
  let dominantPhase = null; // 'impact' | 'pushoff' | 'mixed' | null

  if (grade === 0) {
    phaseType = 'Equilibrada';
    phaseBadge = 'Sin descarga';
    explanation = `Tanto la recepción de impacto (ΔYmin ${impactMm.toFixed(1)} mm) como el impulso (ΔYmax ${pushoffMm.toFixed(1)} mm) están dentro del rango fisiológico (<6 mm).`;
  } else if (impactMm >= 6 && (pushoffMm < 6 || impactMm >= pushoffMm * 1.35)) {
    dominantPhase = 'impact';
    phaseType = 'De Impacto';
    phaseBadge = 'Predomina Impacto (ΔYmin)';
    explanation =
      primaryRegion === 'front'
        ? `Descarga al recibir el peso en ${primaryLimbInfo?.label || regionPhrase} con menor descenso en fase de apoyo (ΔYmin ${impactMm.toFixed(1)} mm vs ΔYmax ${pushoffMm.toFixed(1)} mm).`
        : `Déficit de absorción de carga en ${primaryLimbInfo?.label || regionPhrase} al apoyar el casco (ΔYmin ${impactMm.toFixed(1)} mm vs ΔYmax ${pushoffMm.toFixed(1)} mm).`;
  } else if (pushoffMm >= 6 && (impactMm < 6 || pushoffMm >= impactMm * 1.35)) {
    dominantPhase = 'pushoff';
    phaseType = 'De Impulso';
    phaseBadge = 'Predomina Impulso (ΔYmax)';
    explanation =
      primaryRegion === 'front'
        ? `Asimetría al despegue y extensión en ${primaryLimbInfo?.label || regionPhrase} (ΔYmax ${pushoffMm.toFixed(1)} mm vs ΔYmin ${impactMm.toFixed(1)} mm).`
        : `Déficit de propulsión pélvica en ${primaryLimbInfo?.label || regionPhrase} con menor elevación al despegar (ΔYmax ${pushoffMm.toFixed(1)} mm vs ΔYmin ${impactMm.toFixed(1)} mm).`;
  } else if (impactMm >= 6 && pushoffMm >= 6) {
    dominantPhase = 'mixed';
    phaseType = 'Mixta (Impacto + Impulso)';
    phaseBadge = 'Mixta (ΔYmin + ΔYmax)';
    explanation = `Descarga combinada en recepción de peso (ΔYmin ${impactMm.toFixed(1)} mm) y empuje al despegue (ΔYmax ${pushoffMm.toFixed(1)} mm) sobre ${primaryLimbInfo?.label || regionPhrase}.`;
  } else {
    phaseType = 'Temporal / Cinemática';
    phaseBadge = 'Ritmo / Apoyo';
    explanation = `La asimetría (${asymPct.toFixed(1)}%) se refleja principalmente en tiempo de apoyo o rango articular más que en desplazamiento vertical de cabeza/grupa.`;
  }

  // Secondary / compensatory signal check in the opposite region
  const secondaryPeak = primaryRegion === 'front' ? hindPeak : forePeak;
  const secondaryPct = primaryRegion === 'front' ? hindAsymPct : foreAsymPct;
  const hasCompensatory = grade > 0 && (secondaryPeak >= 6 || secondaryPct > 10);
  const compensatoryLabel =
    primaryRegion === 'front'
      ? `Posible compensación posterior (${secondaryPeak.toFixed(1)} mm · ${secondaryPct.toFixed(1)}%)`
      : `Posible compensación anterior (${secondaryPeak.toFixed(1)} mm · ${secondaryPct.toFixed(1)}%)`;

  const impactTag = getMetricTag(
    impactMm,
    dominantPhase === 'impact' || dominantPhase === 'mixed'
  );
  const pushoffTag = getMetricTag(
    pushoffMm,
    dominantPhase === 'pushoff' || dominantPhase === 'mixed'
  );

  const impactBarPct = Math.min(100, Math.max(6, (impactMm / 25) * 100));
  const pushoffBarPct = Math.min(100, Math.max(6, (pushoffMm / 25) * 100));

  const StatusIcon =
    grade === 0 ? CheckCircle2 : grade <= 2 ? AlertTriangle : ShieldAlert;

  return (
    <div
      className={`rounded-[22px] card-3d p-4 flex flex-col gap-3 shadow-md ${
        compact ? 'text-[11px]' : ''
      }`}
    >
      {/* Header Row: AAEP Grade + Limb + Scale Badge */}
      <div className="flex items-start justify-between gap-2 border-b border-slate-200 dark:border-[#26262A] pb-3">
        <div className="flex items-center gap-2.5 min-w-0">
          <div
            className="w-8 h-8 rounded-full flex items-center justify-center shrink-0"
            style={{ backgroundColor: `${statusColor}20`, color: statusColor }}
          >
            <Stethoscope className="w-4 h-4" />
          </div>
          <div className="min-w-0">
            <div className="flex items-center gap-1.5 flex-wrap">
              <span
                className="font-mono text-[13px] font-extrabold tabular-nums"
                style={{ color: statusColor }}
              >
                Grado {grade}/5
              </span>
              {primaryLimbCode && (
                <span
                  className="font-mono text-[9.5px] font-bold px-2 py-0.5 rounded-full"
                  style={{
                    backgroundColor: `${statusColor}18`,
                    color: statusColor,
                  }}
                >
                  {primaryLimbCode} · {primaryLimbInfo?.label}
                </span>
              )}
            </div>
            <p className="font-mono text-[11px] font-bold text-slate-800 dark:text-white truncate mt-0.5">
              {gradeLabel}
            </p>
          </div>
        </div>

        <span className="font-mono text-[9.5px] px-2 py-0.5 rounded-full bg-slate-100 dark:bg-[#1C1C21] border border-slate-200 dark:border-[#2D2D33] text-slate-500 dark:text-zinc-400 font-semibold shrink-0">
          AAEP · Orientativo
        </span>
      </div>

      {/* 5-Segment AAEP Severity Bar */}
      <div className="flex flex-col gap-1">
        <div className="grid grid-cols-5 gap-1.5">
          {[1, 2, 3, 4, 5].map((step) => {
            const active = grade >= step;
            return (
              <div
                key={step}
                className="h-2 rounded-full transition-all duration-300"
                style={{
                  backgroundColor: active
                    ? statusColor
                    : grade === 0
                    ? '#10B98128'
                    : 'rgba(148, 163, 184, 0.25)',
                }}
              />
            );
          })}
        </div>
        <div className="flex justify-between font-mono text-[8.5px] text-slate-400 dark:text-zinc-500 px-0.5">
          <span>0 · Sano</span>
          <span>1–2 · Leve</span>
          <span>3 · Moderada</span>
          <span>4–5 · Marcada</span>
        </div>
      </div>

      {/* Clinical Summary Banner: Impacto vs Impulso */}
      <div className="rounded-[14px] bg-slate-100 dark:bg-[#1C1C21] border border-slate-200 dark:border-[#2D2D33] p-2.5 flex flex-col gap-1.5 shadow-sm">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <div
              className="w-6 h-6 rounded-full flex items-center justify-center shrink-0"
              style={{ backgroundColor: `${statusColor}22`, color: statusColor }}
            >
              <StatusIcon className="w-3.5 h-3.5" />
            </div>
            <span className="font-mono text-[11px] font-extrabold text-slate-900 dark:text-white truncate">
              Tipo: {phaseType}
            </span>
          </div>
          <span
            className="font-mono text-[9px] font-bold px-2 py-0.5 rounded-full shrink-0"
            style={{ backgroundColor: `${statusColor}20`, color: statusColor }}
          >
            {phaseBadge}
          </span>
        </div>

        <p className="font-mono text-[10.5px] text-slate-700 dark:text-zinc-300 leading-snug">
          {explanation}
        </p>

        {hasCompensatory && (
          <div className="pt-1 border-t border-slate-200/80 dark:border-white/10">
            <span className="inline-flex items-center gap-1 font-mono text-[9.5px] font-semibold text-amber-600 dark:text-amber-400">
              <AlertTriangle className="w-3 h-3 shrink-0" />
              {compensatoryLabel}
            </span>
          </div>
        )}
      </div>

      {/* 2-Column Impacto vs Impulso Breakdown */}
      <div className="grid grid-cols-2 gap-3">
        {/* Impacto */}
        <div className="rounded-[16px] card-3d-recessed p-3 flex flex-col gap-2 shadow-inner">
          <div className="flex items-center justify-between gap-1">
            <span className="font-mono text-[11px] font-bold text-slate-700 dark:text-zinc-200">
              Impacto
            </span>
            <span
              className="font-mono text-[8.5px] font-bold px-1.5 py-0.5 rounded"
              style={{
                backgroundColor: `${impactTag.hex}20`,
                color: impactTag.hex,
              }}
            >
              {impactTag.label}
            </span>
          </div>

          <div className="flex items-baseline justify-between font-mono">
            <span className="text-[15px] font-extrabold text-slate-900 dark:text-white tabular-nums">
              Δ {impactMm.toFixed(1)} mm
            </span>
            <span className="text-[9px] text-slate-400 dark:text-zinc-500">
              ΔYmin
            </span>
          </div>

          <div className="relative h-2.5 rounded-full bg-slate-200 dark:bg-[#141417] overflow-hidden">
            {/* 6mm and 12mm reference ticks on 25mm scale */}
            <div
              className="absolute top-0 bottom-0 w-px bg-slate-400/70 dark:bg-zinc-500/70 z-10"
              style={{ left: '24%' }}
            />
            <div
              className="absolute top-0 bottom-0 w-px bg-slate-400/70 dark:bg-zinc-500/70 z-10"
              style={{ left: '48%' }}
            />
            <div
              className="h-full rounded-full transition-all duration-500"
              style={{
                width: `${impactBarPct}%`,
                backgroundColor: impactTag.hex,
              }}
            />
          </div>

          <span className="font-mono text-[9px] text-slate-500 dark:text-zinc-400 leading-tight">
            Recepción de carga / apoyo
          </span>
        </div>

        {/* Impulso */}
        <div className="rounded-[16px] card-3d-recessed p-3 flex flex-col gap-2 shadow-inner">
          <div className="flex items-center justify-between gap-1">
            <span className="font-mono text-[11px] font-bold text-slate-700 dark:text-zinc-200">
              Impulso
            </span>
            <span
              className="font-mono text-[8.5px] font-bold px-1.5 py-0.5 rounded"
              style={{
                backgroundColor: `${pushoffTag.hex}20`,
                color: pushoffTag.hex,
              }}
            >
              {pushoffTag.label}
            </span>
          </div>

          <div className="flex items-baseline justify-between font-mono">
            <span className="text-[15px] font-extrabold text-slate-900 dark:text-white tabular-nums">
              Δ {pushoffMm.toFixed(1)} mm
            </span>
            <span className="text-[9px] text-slate-400 dark:text-zinc-500">
              ΔYmax
            </span>
          </div>

          <div className="relative h-2.5 rounded-full bg-slate-200 dark:bg-[#141417] overflow-hidden">
            <div
              className="absolute top-0 bottom-0 w-px bg-slate-400/70 dark:bg-zinc-500/70 z-10"
              style={{ left: '24%' }}
            />
            <div
              className="absolute top-0 bottom-0 w-px bg-slate-400/70 dark:bg-zinc-500/70 z-10"
              style={{ left: '48%' }}
            />
            <div
              className="h-full rounded-full transition-all duration-500"
              style={{
                width: `${pushoffBarPct}%`,
                backgroundColor: pushoffTag.hex,
              }}
            />
          </div>

          <span className="font-mono text-[9px] text-slate-500 dark:text-zinc-400 leading-tight">
            Empuje / fase de despegue
          </span>
        </div>
      </div>

      {/* Footer disclaimer */}
      <p className="font-mono text-[9px] text-slate-500 dark:text-zinc-400 pt-1 border-t border-slate-200 dark:border-[#26262A]/60 text-center">
        Estimación biomecánica orientativa (escala AAEP 0–5) · Confirmar con médico veterinario.
      </p>
    </div>
  );
}
