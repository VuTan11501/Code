// ═══════════════════════════════════════════════════
//  OT SALARY ENGINE — pure functions
//  Rates verified from real payslip (2026-04, FJP, TanVC):
//    - HOURLY_WAGE  = (BasicA + LifeDesign + DC) / 160 = ¥1,563
//    - OT base 125% on ALL hours
//    - +10% extra on Sunday hours
//    - +25% extra on night hours (22:00-05:00)
//    - Saturday = weekday (no holiday premium in actual payslip)
//    - Fixed OT allowance ¥20,000/mo paid REGARDLESS of OT done, and it
//      COVERS the first 10h of OT base pay: payslip ot_hours = registered
//      OT hours − 10 (verified Aug–Nov 2026 work months), while Sunday /
//      night premiums are still paid on ALL hours. Monthly OT gross must
//      therefore only count base 125% on hours beyond 10, otherwise the
//      fixed allowance (already inside contract gross) is double-counted.
// ═══════════════════════════════════════════════════

const SALARY = Object.freeze({
  HOURLY_WAGE: 1563,
  OT_BASE_RATE: 1.25,
  SUNDAY_PREMIUM: 0.10,
  NIGHT_PREMIUM: 0.25,
  MAX_HOURS_PER_DAY: 12,
  MAX_HOURS_PER_MONTH: 75,
  NIGHT_REMARK_THRESHOLD: 60,   // hours over → "over 60H OT" remark (no rate change per payslip)
  FIXED_ALLOWANCE_YEN: 20000,
  FIXED_ALLOWANCE_COVERED_HOURS: 10,
});

// Hours of OT base pay covered by the fixed allowance (payslip evidence:
// ot_hours = registered − 10h exactly, Aug–Nov 2026). Note this is 10h,
// not 20000/(1563*1.25) ≈ 10.24h.
const FIXED_ALLOWANCE_HOURS = SALARY.FIXED_ALLOWANCE_COVERED_HOURS;

// ─── Date helpers (avoid ISO parsing pitfalls) ───
function _parseYmd(dateStr) {
  // Returns local-midnight Date for the calendar date (browser TZ irrelevant
  // because we only use .getDay() which is local).
  const [y, m, d] = dateStr.split('-').map(Number);
  return new Date(y, m - 1, d);
}

function _addCalendarDays(dateStr, n) {
  const dt = _parseYmd(dateStr);
  dt.setDate(dt.getDate() + n);
  return `${dt.getFullYear()}-${String(dt.getMonth()+1).padStart(2,'0')}-${String(dt.getDate()).padStart(2,'0')}`;
}

function _dayOfWeekJST(dateStr) {
  // Local getDay() is safe when constructed via (y, m-1, d).
  return _parseYmd(dateStr).getDay();   // 0=Sun..6=Sat
}

// ─── Core: split OT request into per-calendar-day segments ───
// Generic loop, handles any duration (not just 2 days).
// Returns: [{date, dayOfWeek, minutes, nightMinutes}, ...]
function splitOtByDay(ot) {
  if (!ot || !ot.date || !ot.start || !ot.end) return [];
  const [sH, sM] = ot.start.split(':').map(Number);
  const [eH, eM] = ot.end.split(':').map(Number);
  const startMin = sH * 60 + sM;
  let endMin = eH * 60 + eM;
  // Cross-midnight: end <= start means rollover.
  if (endMin <= startMin) { endMin += 24 * 60; }

  // Determine paid duration:
  //  - If ot.hours present, trust it (it's the API-authoritative value, already
  //    accounting for any break deduction or 12h/day cap).
  //  - If absent, clamp the raw span to MAX_HOURS_PER_DAY (defensive — without
  //    ot.hours we cannot know the break, but DokoKin will never pay >12h/day).
  const rawSpan = endMin - startMin;
  let paidMin = rawSpan;
  if (ot.hours != null && !isNaN(ot.hours)) {
    const capMin = Math.round(Number(ot.hours) * 60);
    if (capMin > 0) paidMin = Math.min(rawSpan, capMin);
  } else {
    paidMin = Math.min(rawSpan, SALARY.MAX_HOURS_PER_DAY * 60);
  }
  endMin = startMin + paidMin;

  // Start-date day-of-week — used by salary engine for SUNDAY classification
  // because DokoKin/payslip attribute Sunday premium by REQUEST START DATE
  // (see gh_ot_creator.py: sundayWorkingtime = ot_hours if is_sun else 0).
  const startDow = _dayOfWeekJST(ot.date);

  const segments = [];
  let cursor = startMin;
  let dateStr = ot.date;
  while (cursor < endMin) {
    const segEnd = Math.min(endMin, Math.ceil((cursor + 1) / (24 * 60)) * (24 * 60));
    const segStartLocal = cursor % (24 * 60);
    const segEndLocal = segEnd % (24 * 60) === 0 && segEnd > cursor ? 24 * 60 : (segEnd % (24 * 60));
    const minutes = segEnd - cursor;
    const nightMinutes = _nightOverlapMinutes(segStartLocal, segEndLocal);
    segments.push({
      date: dateStr,
      dayOfWeek: _dayOfWeekJST(dateStr),    // calendar-day dow (for display)
      startDow,                              // start-date dow (for Sunday rate)
      minutes,
      nightMinutes,
    });
    cursor = segEnd;
    if (cursor < endMin) {
      dateStr = _addCalendarDays(dateStr, 1);
    }
  }
  return segments;
}

// Night zone within a single calendar day = [00:00, 05:00) ∪ [22:00, 24:00)
// Inputs in minutes-of-day [0, 1440].
function _nightOverlapMinutes(startMin, endMin) {
  const zones = [[0, 300], [1320, 1440]];
  let total = 0;
  for (const [zs, ze] of zones) {
    total += Math.max(0, Math.min(endMin, ze) - Math.max(startMin, zs));
  }
  return total;
}

// ─── Per-entry breakdown (for table column display) ───
// IMPORTANT: SUNDAY classification by START DATE (matches DokoKin payload
// `sundayWorkingtime = ot_hours if is_sun else 0`), not by calendar segment.
// NIGHT is segment-based (matches gh_ot_creator.calculate_night_hours which
// counts minute-by-minute overlap with 22:00-05:00 across the whole window).
function calcOtBreakdown(ot) {
  const segments = splitOtByDay(ot);
  let totalMin = 0, sundayMin = 0, nightMin = 0;
  const startIsSunday = segments.length > 0 && segments[0].startDow === 0;
  for (const s of segments) {
    totalMin += s.minutes;
    nightMin += s.nightMinutes;
  }
  if (startIsSunday) sundayMin = totalMin;     // entire OT counts as Sunday
  const w = SALARY.HOURLY_WAGE;
  const baseOT = (totalMin / 60) * w * SALARY.OT_BASE_RATE;
  const sundayPremium = (sundayMin / 60) * w * SALARY.SUNDAY_PREMIUM;
  const nightPremium = (nightMin / 60) * w * SALARY.NIGHT_PREMIUM;
  // Use Math.floor per payslip evidence (Apr 2026 line 3.8: 54.52*1563*1.25 =
  // 106519.5 → payslip shows 106,512, consistent with floor on exact minutes).
  // Each line individually floored, then summed → matches payslip line-level math.
  return {
    totalHours: totalMin / 60,
    sundayHours: sundayMin / 60,
    nightHours: nightMin / 60,
    weekdayHours: (totalMin - sundayMin) / 60,
    baseOT, sundayPremium, nightPremium,
    gross: Math.floor(baseOT) + Math.floor(sundayPremium) + Math.floor(nightPremium),
    segments,
  };
}

// ─── Monthly summary (rounds at line-level, like payslip) ───
function calcMonthlySummary(otList) {
  let totalMin = 0, sundayMin = 0, nightMin = 0;
  for (const ot of (otList || [])) {
    const segs = splitOtByDay(ot);
    if (segs.length === 0) continue;
    const startIsSunday = segs[0].startDow === 0;
    let entryTotal = 0, entryNight = 0;
    for (const s of segs) {
      entryTotal += s.minutes;
      entryNight += s.nightMinutes;
    }
    totalMin += entryTotal;
    nightMin += entryNight;
    if (startIsSunday) sundayMin += entryTotal;   // entire entry attributed to Sunday line
  }
  const w = SALARY.HOURLY_WAGE;
  // First FIXED_ALLOWANCE_COVERED_HOURS of OT base pay are covered by the
  // ¥20,000 fixed allowance (already in contract gross) — payslip only
  // pays base 125% beyond that. Sunday/night premiums apply to all hours.
  const totalHours = totalMin / 60;
  const coveredHours = Math.min(totalHours, SALARY.FIXED_ALLOWANCE_COVERED_HOURS);
  const payableBaseHours = Math.max(0, totalHours - SALARY.FIXED_ALLOWANCE_COVERED_HOURS);
  // Floor per-line (matches payslip math; standard rounding overcounts vs payslip).
  const baseOTLine = Math.floor(payableBaseHours * w * SALARY.OT_BASE_RATE);
  const sundayLine = Math.floor((sundayMin / 60) * w * SALARY.SUNDAY_PREMIUM);
  const nightLine = Math.floor((nightMin / 60) * w * SALARY.NIGHT_PREMIUM);
  const gross = baseOTLine + sundayLine + nightLine;
  return {
    totalHours,
    coveredHours,
    payableBaseHours,
    sundayHours: sundayMin / 60,
    nightHours: nightMin / 60,
    weekdayHours: (totalMin - sundayMin) / 60,
    baseOTLine,
    sundayLine,
    nightLine,
    gross,
    fixedAllowanceYen: SALARY.FIXED_ALLOWANCE_YEN,
    fixedAllowanceHours: FIXED_ALLOWANCE_HOURS,
    netExtra: gross,
    hoursPctMonth: (totalMin / 60) / SALARY.MAX_HOURS_PER_MONTH,
    nightPctRemark: (nightMin / 60) / SALARY.NIGHT_REMARK_THRESHOLD,
  };
}

// ─── Formatters ───
function formatYen(n) {
  if (n == null || isNaN(n)) return '¥0';
  return '¥' + Math.round(n).toLocaleString('en-US');
}

function formatHours(h) {
  if (h == null || isNaN(h)) return '0h';
  return h === Math.floor(h) ? `${h}h` : `${h.toFixed(2).replace(/\.?0+$/, '')}h`;
}

// ═══════════════════════════════════════════════════
//  DEDUCTIONS & TAKE-HOME (Phase 3)
//  Calibrated against real Apr 2026 payslip (TanVC, FJP).
//  ★ ALL FIGURES = ESTIMATE. Final payslip may differ ¥500–¥2000
//    due to year-end adjustment, bonus months, table rounding.
//  Profile fields are configurable in localStorage (Settings later).
// ═══════════════════════════════════════════════════

const DEDUCTIONS = Object.freeze({
  // Insurance rates (Apr 2026 payslip line 4.1-4.3)
  HEALTH_RATE: 0.0475,           // 4.75% × standardInsuranceAmount
  WELFARE_RATE: 0.0915,          // 9.15% × standardInsuranceAmount
  UNEMPLOYMENT_RATE: 0.005,      // 0.5% × grossIncome (scales with OT)
  // Defaults — override via profile
  STANDARD_INSURANCE_AMOUNT: 380000,   // revised Oct 2026 payslip (定時決定: Apr–Jun avg → Sep premium)
  CONTRACT_GROSS: 270000,              // line 1.x sum (basic + life design + fixed allowance)
  RESIDENT_TAX: 18500,                 // Jul–May regular amount; Jun 2026 was ¥19,200 (remainder month)
  TRAVEL_ALLOWANCE: 0,                 // line 3.7
});

// ─── Japan 源泉徴収月額表 甲欄 (dependents=0) ───
// CALIBRATED against TanVC's real payslip history (FJP, 22 monthly slips
// 2024-08 → 2026-06). Anchors are actual (A, tax) pairs from payslips:
//
//   PRIMARY (2026 table — used for OT estimates today):
//     • Jan 2026: A=  83,901 → ¥0       (under 88k threshold)
//     • Apr 2026: A= 351,790 → ¥11,730
//     • Jun 2026: A= 388,729 → ¥14,670  ← NEW (May work, Jun payslip)
//     • Mar 2026: A= 510,168 → ¥29,660
//     • Feb 2026: A= 534,526 → ¥33,580
//
//   SECONDARY (2025 H2 — fills lower brackets where 2026 has no data;
//   2025 rates are slightly higher than 2026 for the same A, so this is
//   a mildly conservative approximation):
//     • Jul 2025: A= 226,815 → ¥5,680
//     • Sep 2025: A= 252,083 → ¥6,640
//     • Oct 2025: A= 295,658 → ¥8,140
//
// 2024 H2 data deliberately excluded (distorted by 定額減税 ¥30k tax cut).
// Linear interpolation between points. Accuracy: exact at anchors, ±¥300
// elsewhere in the 200k–540k range. Above 600k extrapolated at ~16%.
const _INCOME_TAX_TABLE = [
  // [A_yen, monthly_tax_yen]
  [0,        0],
  [88000,    0],
  [105000,   700],
  [150000,   2500],
  [200000,   4500],
  [226815,   5680],    // 2025-H2 anchor
  [252083,   6640],    // 2025-H2 anchor
  [274565,   6960],    // ★ 2026 anchor — Dec 2026 payslip (Nov work)
  [295658,   8140],    // 2025-H2 anchor
  [351790,   11730],   // ★ 2026 anchor — Apr 2026 payslip
  [388729,   14670],   // ★ 2026 anchor — Jun 2026 payslip (A=taxable from May work)
  [510168,   29660],   // ★ 2026 anchor — Mar 2026 payslip
  [534526,   33580],   // ★ 2026 anchor — Feb 2026 payslip
  [600000,   44100],   // extrap (~16% marginal)
  [700000,   60100],
  [800000,   76100],
  [900000,   92100],
  [1000000,  108100],
  [1500000,  198100],
  [2000000,  288100],
];
const _DEPENDENT_ALLOWANCE_YEN = 31667;   // ≈ ¥380k/12, rough per-dep monthly deduction

function _incomeTaxMonthlyWithholding(A, dependents = 0) {
  if (!isFinite(A) || A <= 0) return 0;
  const table = _INCOME_TAX_TABLE;
  let tax;
  if (A <= table[0][0]) tax = 0;
  else if (A >= table[table.length - 1][0]) {
    // Extrapolate with last slope
    const [a2, t2] = table[table.length - 1];
    const [a1, t1] = table[table.length - 2];
    const slope = (t2 - t1) / (a2 - a1);
    tax = t2 + (A - a2) * slope;
  } else {
    for (let i = 0; i < table.length - 1; i++) {
      const [a1, t1] = table[i];
      const [a2, t2] = table[i + 1];
      if (A >= a1 && A <= a2) {
        tax = t1 + (A - a1) * (t2 - t1) / (a2 - a1);
        break;
      }
    }
  }
  // Adjust for dependents (allowance subtracted from each band)
  tax -= dependents * _DEPENDENT_ALLOWANCE_YEN * 0.10;   // rough — full table per-dep is complex
  return Math.max(0, Math.floor(tax));
}

// ─── Full monthly take-home estimate ───
// grossIncome = total of line 3 on payslip (base + OT + allowances, EXCL company receivable line 5).
// Returns object with all components. Does NOT model company receivable (rent/management fee),
// which varies and is deducted in line 5 of payslip after net.
function calcMonthlyEstimate(grossIncome, profile = {}) {
  const p = {
    standardInsurance: profile.standardInsurance ?? DEDUCTIONS.STANDARD_INSURANCE_AMOUNT,
    residentTax:       profile.residentTax       ?? DEDUCTIONS.RESIDENT_TAX,
    travelAllowance:   profile.travelAllowance   ?? DEDUCTIONS.TRAVEL_ALLOWANCE,
    dependents:        profile.dependents        ?? 0,
  };
  const health      = Math.floor(p.standardInsurance * DEDUCTIONS.HEALTH_RATE);
  const welfare     = Math.floor(p.standardInsurance * DEDUCTIONS.WELFARE_RATE);
  const unemployment = Math.floor(grossIncome * DEDUCTIONS.UNEMPLOYMENT_RATE);
  const insuranceTotal = health + welfare + unemployment;
  const taxableForWithholding = grossIncome - insuranceTotal - p.travelAllowance;
  const incomeTax = _incomeTaxMonthlyWithholding(taxableForWithholding, p.dependents);
  const totalDeductions = insuranceTotal + incomeTax + p.residentTax;
  const takeHome = grossIncome - totalDeductions;
  return {
    grossIncome,
    health, welfare, unemployment,
    insuranceTotal,
    taxableForWithholding,
    incomeTax,
    residentTax: p.residentTax,
    totalDeductions,
    takeHome,
  };
}

// ─── DELTA take-home from a given OT gross amount ───
// Uses two-state full-estimate to capture bracket transitions correctly.
// `currentMonthOtGross` = OT income already in the month (so marginal stacks).
function calcTakeHomeDelta(otGrossDelta, profile = {}, currentMonthOtGross = 0) {
  const p = profile;
  const contractGross = (p && p.contractGross) ?? DEDUCTIONS.CONTRACT_GROSS;
  // The first 10h of OT base pay (~¥19,538) is covered by the fixed
  // allowance already inside contractGross; only OT gross beyond that
  // coverage is actually paid on top. Approximate coverage in yen —
  // Sunday/night premiums inside otGrossDelta are paid regardless, so
  // this slightly understates delta for premium-heavy entries under 10h.
  const coveredYen = SALARY.FIXED_ALLOWANCE_COVERED_HOURS * SALARY.HOURLY_WAGE * SALARY.OT_BASE_RATE;
  const payable = (g) => Math.max(0, g - coveredYen);
  const payableDelta = payable(currentMonthOtGross + otGrossDelta) - payable(currentMonthOtGross);
  const baseTotalGross = contractGross + payable(currentMonthOtGross);
  const withExtraGross = baseTotalGross + payableDelta;
  const base = calcMonthlyEstimate(baseTotalGross, p);
  const withExtra = calcMonthlyEstimate(withExtraGross, p);
  return {
    grossDelta: payableDelta,
    takeHomeDelta: withExtra.takeHome - base.takeHome,
    insuranceDelta: withExtra.insuranceTotal - base.insuranceTotal,
    taxDelta: withExtra.incomeTax - base.incomeTax,
    effectiveKeepRate: payableDelta > 0
      ? (withExtra.takeHome - base.takeHome) / payableDelta
      : 0,
    base, withExtra,
  };
}


// ─── Annual payroll change calendar (Japan) ───
// Amounts deducted from salary change at fixed points each year. Estimates
// whose baseline payslip predates a change boundary are stale for that
// component — surface a warning instead of silently reusing old amounts.
//   • Resident tax （住民税特別徴収）: new annual amount from JUNE pay
//     (based on prior-year income; notice arrives May). June itself is
//     usually higher — the annual remainder is loaded into June, Jul–May
//     are equal. Verified: Jun 2026 ¥19,200 → Jul 2026–May 2027 ¥18,500.
//   • Standard remuneration （標準報酬月額， 定時決定）: decided from Apr–Jun
//     remuneration, applies to Sep premiums → first visible in OCTOBER pay
//     (premiums deducted one month in arrears). Verified: Oct 2026 payslip
//     std ¥280,000 → ¥380,000. 随時改定 can also revise mid-year after a
//     fixed-wage change shifts the grade by ≥2 for 3 consecutive months.
//   • Health insurance rate （協会けんぽ）: revised from MARCH premiums →
//     APRIL pay. Employment insurance rate: revised each APRIL.
//     Pension rate fixed at 18.3% since Sep 2017.
// Returns [{code, message}] for boundaries in (baselineMonth, payMonth].
function payrollChangeWarnings(baselineMonth, payMonth) {
  const warnings = [];
  if (!baselineMonth || !payMonth || payMonth <= baselineMonth) return warnings;
  const [by] = baselineMonth.split('-').map(Number);
  const [py] = payMonth.split('-').map(Number);
  for (let y = by; y <= py; y++) {
    const jun = `${y}-06`, oct = `${y}-10`, apr = `${y}-04`;
    if (baselineMonth < jun && jun <= payMonth) {
      warnings.push({ code: 'resident-tax-revision',
        message: `Resident tax revises from June ${y} pay (prior-year income; June carries the annual remainder, Jul–May equal) — baseline amount may be stale.` });
    }
    if (baselineMonth < oct && oct <= payMonth) {
      warnings.push({ code: 'standard-remuneration-revision',
        message: `Standard remuneration （定時決定 from Apr–Jun pay) revises from September ${y} premiums, first seen in October pay — insurance amounts may change.` });
    }
    if (baselineMonth < apr && apr <= payMonth) {
      warnings.push({ code: 'insurance-rate-revision',
        message: `Health/employment insurance rates revise around April ${y} pay — insurance amounts may change slightly.` });
    }
  }
  return warnings;
}


// ─── Auto-projection of annual revisions from payslip history ───
// Standard remuneration grade table (health/pension shared range):
// [remuneration lower bound, standard remuneration]. Pension caps at
// ¥650,000; health continues above but is irrelevant at current salary.
const _STANDARD_GRADES = [
  [0,88000],[93000,98000],[101000,104000],[107000,110000],[114000,118000],
  [122000,126000],[130000,134000],[138000,142000],[146000,150000],
  [155000,160000],[165000,170000],[175000,180000],[185000,190000],
  [195000,200000],[210000,220000],[230000,240000],[250000,260000],
  [270000,280000],[290000,300000],[310000,320000],[330000,340000],
  [350000,360000],[370000,380000],[395000,410000],[425000,440000],
  [455000,470000],[485000,500000],[515000,530000],[545000,560000],
  [575000,590000],[605000,620000],[635000,650000],
];
function standardRemunerationFor(avgRemuneration) {
  let std = _STANDARD_GRADES[0][1];
  for (const [lo, v] of _STANDARD_GRADES) if (avgRemuneration >= lo) std = v;
  return std;
}

// 定時決定： standard remuneration from Apr–Jun remuneration of `year`,
// first visible in October pay of the same year. Backtest: Apr–Jun 2026
// avg ¥386,346 → ¥380,000, exactly the Oct 2026 payslip. Apr–Jun 2025
// avg ¥270,667 → ¥280,000, exactly the Oct 2025 payslip.
function predictStandardRemuneration(payslips, year) {
  const slips = [4, 5, 6].map(m =>
    (payslips || []).find(p => p && !p.bonus && p.month === `${year}-${String(m).padStart(2, '0')}`));
  if (slips.some(p => !p || !p.gross)) return null;
  const avg = slips.reduce((a, p) => a + p.gross, 0) / 3;
  const standard = standardRemunerationFor(avg);
  return {
    year, avgRemuneration: Math.round(avg), standard,
    health: Math.floor(standard * DEDUCTIONS.HEALTH_RATE),
    welfare: Math.floor(standard * DEDUCTIONS.WELFARE_RATE),
    effectivePayMonth: `${year}-10`,
  };
}

// Employment income deduction （給与所得控除） standard table.
function _employmentIncomeDeduction(gross) {
  if (gross <= 1625000) return 650000;
  if (gross <= 1800000) return gross * 0.4 - 100000;
  if (gross <= 3600000) return gross * 0.3 + 80000;
  if (gross <= 6600000) return gross * 0.2 + 440000;
  if (gross <= 8500000) return gross * 0.1 + 1100000;
  return 1950000;
}

// Resident tax （特別徴収） for June `year` – May `year+1`, from prior-year
// income in payslip history. Annual = 10% of (employment income − social
// insurance − ¥430,000 basic deduction) + ¥5,000 per-capita, calibrated
// −¥1,000 against the actual FY2026 amount (¥222,700 = Jun ¥19,200 +
// 11 × ¥18,500; formula alone gives ¥223,700). June carries the remainder.
function predictResidentTax(payslips, year) {
  const prior = (payslips || []).filter(p => p && p.month && p.month.startsWith(`${year - 1}-`));
  const monthly = prior.filter(p => !p.bonus && p.gross);
  if (monthly.length < 12) return null;
  let gross = 0, social = 0;
  for (const p of prior) {
    const g = p.gross ?? ((p.deductions?.taxable_income || 0) + (p.deductions?.insurance_total || 0));
    gross += g;
    social += p.deductions?.insurance_total || 0;
  }
  const employmentIncome = gross - _employmentIncomeDeduction(gross);
  const taxable = Math.max(0, Math.floor((employmentIncome - social - 430000) / 1000) * 1000);
  const annual = Math.round(taxable * 0.10) + 5000 - 1000;
  const regular = Math.floor(annual / 12 / 100) * 100;
  return {
    year, priorYearGross: gross, annual,
    june: annual - regular * 11, regular,
    effectivePayMonth: `${year}-06`,
  };
}

// Projected deduction overrides for a target pay month, derived purely
// from payslip history — no manual updates needed at revision points.
// Only applies a projection when the latest actual payslip before the
// boundary still carries the old amount (once a real slip with the new
// amount exists, baseline logic already uses it).
function autoProjectDeductions(payslips, payMonth) {
  const out = { notes: [] };
  if (!Array.isArray(payslips) || !payMonth) return out;
  const [y, m] = payMonth.split('-').map(Number);
  const latestBefore = (boundary) => payslips
    .filter(p => p && !p.bonus && p.month && p.month < boundary)
    .sort((a, b) => (a.month < b.month ? -1 : 1)).pop();

  if (m >= 10) {
    const pred = predictStandardRemuneration(payslips, y);
    const before = latestBefore(`${y}-10`);
    if (pred && before && before.contract?.standard_insurance !== pred.standard) {
      out.standardInsurance = pred.standard;
      out.health = pred.health;
      out.welfare = pred.welfare;
      out.notes.push(`Insurance auto-projected: standard remuneration ¥${pred.standard.toLocaleString()} from Apr–Jun ${y} avg ¥${pred.avgRemuneration.toLocaleString()} （定時決定， Oct pay).`);
    }
  }
  if (m >= 6) {
    const pred = predictResidentTax(payslips, y);
    const before = latestBefore(`${y}-06`);
    const amount = m === 6 ? pred?.june : pred?.regular;
    if (pred && before && before.deductions?.resident_tax !== amount) {
      out.residentTax = amount;
      out.notes.push(`Resident tax auto-projected: ¥${amount.toLocaleString()}/mo from ${y - 1} income ¥${pred.priorYearGross.toLocaleString()} (annual ¥${pred.annual.toLocaleString()}, Jun ¥${pred.june.toLocaleString()} then ¥${pred.regular.toLocaleString()}).`);
    }
  }
  return out;
}

// ─── Full-month NET take-home: uses real payslip as fixed-cost baseline ───
// Inputs:
//   otGross         — total OT gross income for the month (from calcMonthlySummary)
//   baselinePayslip — most recent parsed payslip object (from payslip-history.json)
//                     used to extract "fixed-ish" components: rent, mgmt fee,
//                     resident tax, standard insurance amount, etc.
//   opts.basicSalaryIndex — override the 2.3 "Basic salary index" (default 1.0,
//                           which means full month worked)
//
// Returns full breakdown matching payslip lines:
//   gross           — base contract × index + fixed allowance + OT gross
//   insurance_total — health + welfare (from baseline) + unemployment (computed)
//   income_tax      — from calibrated _INCOME_TAX_TABLE
//   resident_tax    — from baseline
//   total_deductions, net_after_tax (line 7)
//   company_receivables — copied from baseline (rent, net fee, mgmt fee, …)
//   take_home       — line 8 equivalent
function calcFullMonthEstimate(otGross, baselinePayslip, opts = {}) {
  const idx = Number(opts.basicSalaryIndex ?? 1.0);
  const baseA = baselinePayslip?.contract?.basic_a ?? 195000;
  const baseB = baselinePayslip?.contract?.basic_b ?? 55000;
  const fixedAllow = baselinePayslip?.contract?.fixed_allowance ?? 20000;
  const stdIns = baselinePayslip?.contract?.standard_insurance
    ?? baselinePayslip?.deductions?.insurance_total
    ?? DEDUCTIONS.STANDARD_INSURANCE_AMOUNT;
  let health = baselinePayslip?.deductions?.health_insurance
    ?? Math.floor(stdIns * DEDUCTIONS.HEALTH_RATE);
  let welfare = baselinePayslip?.deductions?.welfare_insurance
    ?? Math.floor(stdIns * DEDUCTIONS.WELFARE_RATE);
  // Auto-project annual revisions from history when payslips are supplied,
  // so June resident-tax / October insurance changes need no manual edit.
  const projection = autoProjectDeductions(opts.payslips, opts.payMonth);
  if (projection.health != null) { health = projection.health; welfare = projection.welfare; }
  if (projection.residentTax != null) residentTax = projection.residentTax;
  let residentTax = baselinePayslip?.deductions?.resident_tax ?? DEDUCTIONS.RESIDENT_TAX;
  const travelAllow = baselinePayslip?.contract?.travel_allowance ?? DEDUCTIONS.TRAVEL_ALLOWANCE;
  const companyRecv = baselinePayslip?.company_receivables?.total ?? 0;

  // Gross: base scales with index, OT is already month-actual
  const contractGross = Math.floor((baseA + baseB + fixedAllow) * idx);
  const gross = contractGross + Math.round(otGross);

  // Unemployment scales with gross
  const unemployment = Math.floor(gross * DEDUCTIONS.UNEMPLOYMENT_RATE);
  const insuranceTotal = health + welfare + unemployment;

  // Income tax (calibrated table)
  const taxable = gross - insuranceTotal - travelAllow;
  const incomeTax = _incomeTaxMonthlyWithholding(taxable, opts.dependents ?? 0);

  const totalDeductions = insuranceTotal + incomeTax + residentTax;
  const netAfterTax = gross - totalDeductions;
  const takeHome = netAfterTax - companyRecv;
  const warnings = payrollChangeWarnings(baselinePayslip?.month, opts.payMonth)
    .filter(w => !(w.code === 'standard-remuneration-revision' && projection.health != null)
              && !(w.code === 'resident-tax-revision' && projection.residentTax != null));

  return {
    estimated: true,
    warnings,
    projectionNotes: projection.notes,
    basicSalaryIndex: idx,
    contractGross,
    otGross: Math.round(otGross),
    gross,
    health, welfare, unemployment,
    insuranceTotal,
    taxable,
    incomeTax,
    residentTax,
    totalDeductions,
    companyReceivables: companyRecv,
    netAfterTax,
    takeHome,
  };
}

// Lookup most recent payslip from a parsed payslip-history list.
// Returns the latest non-bonus monthly slip whose month <= targetMonth ('YYYY-MM'),
// or the most recent one if no target given.
function pickBaselinePayslip(payslips, targetMonth) {
  if (!Array.isArray(payslips) || !payslips.length) return null;
  const monthlies = payslips.filter(p => p && !p.bonus && p.month && p.take_home);
  if (!monthlies.length) return null;
  monthlies.sort((a, b) => (a.month < b.month ? -1 : 1));
  if (!targetMonth) return monthlies[monthlies.length - 1];
  // Find latest with month < targetMonth (so estimates use PRIOR slip, not current)
  let best = null;
  for (const p of monthlies) {
    if (p.month < targetMonth) best = p;
    else break;
  }
  return best || monthlies[0];
}

// Convenience: find exact-match payslip for a month
function findPayslipForMonth(payslips, month) {
  if (!Array.isArray(payslips) || !month) return null;
  return payslips.find(p => p && p.month === month && !p.bonus) || null;
}

// ─── PAYROLL CYCLE HELPERS ───────────────────────────────────────────────
// At FJP the salary cycle is: work done in month X (incl. all OT) is paid
// on day 22 of month X+1. So `payslip.month` (= pay-date month) corresponds
// to work done in `payslip.month − 1`. Use these helpers whenever the
// surrounding code thinks in terms of WORK MONTH (e.g. timesheet view, OT
// planner calendar) instead of pay-date.
const PAY_DAY_OF_MONTH = 22;
function _shiftMonth(ym, delta) {
  if (!ym) return ym;
  const [y, m] = ym.split('-').map(Number);
  const d = new Date(Date.UTC(y, m - 1 + delta, 1));
  return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, '0')}`;
}
function workMonthToPayMonth(workMonth) { return _shiftMonth(workMonth, 1); }
function payMonthToWorkMonth(payMonth)  { return _shiftMonth(payMonth, -1); }

// Find payslip whose work-month equals `workMonth` (i.e. payslip.month = wm+1)
function findPayslipForWorkMonth(payslips, workMonth) {
  return findPayslipForMonth(payslips, workMonthToPayMonth(workMonth));
}

// Latest baseline payslip representing work strictly older than `workMonth`.
// Equivalent to pickBaselinePayslip(payslips, payMonth(workMonth)) so the
// real payslip for `workMonth` (if any) is excluded.
function pickBaselineForWorkMonth(payslips, workMonth) {
  return pickBaselinePayslip(payslips, workMonthToPayMonth(workMonth));
}

// Returns "May 22, 2026" given workMonth "2026-04" (pay date for that work)
function formatPayDate(workMonth) {
  const pay = workMonthToPayMonth(workMonth);
  if (!pay) return '';
  const [y, m] = pay.split('-').map(Number);
  const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  return `${months[m - 1]} ${PAY_DAY_OF_MONTH}, ${y}`;
}

// Expose for ot-planner.js (vanilla, no module system)
window.OT_SALARY = {
  SALARY, FIXED_ALLOWANCE_HOURS, DEDUCTIONS, PAY_DAY_OF_MONTH,
  splitOtByDay, calcOtBreakdown, calcMonthlySummary,
  calcMonthlyEstimate, calcTakeHomeDelta,
  calcFullMonthEstimate, payrollChangeWarnings, autoProjectDeductions,
  predictStandardRemuneration, predictResidentTax, standardRemunerationFor, pickBaselinePayslip, findPayslipForMonth,
  workMonthToPayMonth, payMonthToWorkMonth,
  findPayslipForWorkMonth, pickBaselineForWorkMonth, formatPayDate,
  formatYen, formatHours,
};
