// Unit tests for the OT salary engine (docs/js/ot-salary.js).
// These pure functions drive the lost-OT detection and take-home estimates,
// so regressions here cause user-visible salary mistakes.
import { describe, it, expect, beforeAll } from 'vitest';
import { loadDocsScripts } from './_loader.mjs';

let OT;
beforeAll(() => {
  const ctx = loadDocsScripts(['ot-salary.js']);
  OT = ctx.window.OT_SALARY;
  if (!OT) throw new Error('OT_SALARY not exported');
});

describe('splitOtByDay', () => {
  it('returns one segment for a single-day weekday OT', () => {
    // 2026-05-07 is a Thursday
    const segs = OT.splitOtByDay({ date: '2026-05-07', start: '18:00', end: '21:00', hours: 3 });
    expect(segs).toHaveLength(1);
    expect(segs[0].minutes).toBe(180);
    expect(segs[0].nightMinutes).toBe(0);
    expect(segs[0].startDow).toBe(4); // Thu
  });

  it('splits across midnight into two calendar-day segments', () => {
    // 2026-05-07 21:00 → 2026-05-08 02:00 = 5h, with 22:00-02:00 = 4h night
    const segs = OT.splitOtByDay({ date: '2026-05-07', start: '21:00', end: '02:00', hours: 5 });
    expect(segs).toHaveLength(2);
    expect(segs[0].date).toBe('2026-05-07');
    expect(segs[1].date).toBe('2026-05-08');
    const totalMin = segs.reduce((a, s) => a + s.minutes, 0);
    const totalNight = segs.reduce((a, s) => a + s.nightMinutes, 0);
    expect(totalMin).toBe(300);
    expect(totalNight).toBe(240); // 22-24 (120) + 00-02 (120)
    // Sunday rate is keyed off the START day (Thu)
    expect(segs[0].startDow).toBe(4);
    expect(segs[1].startDow).toBe(4);
  });

  it('clamps paid minutes to ot.hours when present (break deduction)', () => {
    // Raw 3h span but only 2h paid (break deducted in DokoKin)
    const segs = OT.splitOtByDay({ date: '2026-05-07', start: '18:00', end: '21:00', hours: 2 });
    expect(segs[0].minutes).toBe(120);
  });

  it('returns [] for malformed input', () => {
    expect(OT.splitOtByDay(null)).toEqual([]);
    expect(OT.splitOtByDay({ date: '2026-05-07' })).toEqual([]);
  });
});

describe('calcOtBreakdown', () => {
  it('attributes entire OT to Sunday when start day is Sunday', () => {
    // 2026-05-10 is a Sunday
    const b = OT.calcOtBreakdown({ date: '2026-05-10', start: '09:00', end: '12:00', hours: 3 });
    expect(b.totalHours).toBe(3);
    expect(b.sundayHours).toBe(3);
    expect(b.nightHours).toBe(0);
    // weekday wage * 3h * 1.25 + sunday premium 3h * 0.10
    const w = OT.SALARY.HOURLY_WAGE;
    const expected = Math.floor(3 * w * 1.25) + Math.floor(3 * w * 0.10);
    expect(b.gross).toBe(expected);
  });

  it('weekday entry has no sunday premium', () => {
    const b = OT.calcOtBreakdown({ date: '2026-05-07', start: '18:00', end: '20:00', hours: 2 });
    expect(b.sundayHours).toBe(0);
    expect(b.weekdayHours).toBe(2);
  });

  it('adds night premium for 22:00-05:00 overlap', () => {
    // 21:00 → 24:00 = 3h, 2h of which is night (22-24)
    const b = OT.calcOtBreakdown({ date: '2026-05-07', start: '21:00', end: '00:00', hours: 3 });
    expect(b.nightHours).toBe(2);
  });
});

describe('calcMonthlySummary', () => {
  it('sums multiple entries with line-level floor', () => {
    const list = [
      { date: '2026-05-07', start: '18:00', end: '21:00', hours: 3 }, // 3h weekday
      { date: '2026-05-08', start: '18:00', end: '21:00', hours: 3 }, // 3h weekday
    ];
    const s = OT.calcMonthlySummary(list);
    expect(s.totalHours).toBe(6);
    expect(s.sundayHours).toBe(0);
    // First 10h of OT base pay is covered by the ¥20,000 fixed allowance
    // (payslip ot_hours = registered − 10), so 6h weekday OT pays ¥0 extra.
    expect(s.coveredHours).toBe(6);
    expect(s.payableBaseHours).toBe(0);
    expect(s.gross).toBe(0);
  });

  it('pays base only beyond 10 covered hours, premiums on all hours', () => {
    // Nov 2026 work month: 37.25h registered (23h Sunday, 6h night) →
    // Dec payslip OT lines ¥53,077 + ¥3,582 + ¥2,371 (hours rounded in slip)
    const list = [
      { date: '2026-11-01', start: '09:00', end: '08:00', hours: 23 }, // Sunday start
      { date: '2026-11-05', start: '18:00', end: '08:15', hours: 14.25 },
    ];
    const s = OT.calcMonthlySummary(list);
    expect(s.totalHours).toBe(37.25);
    expect(s.payableBaseHours).toBe(27.25);
    const w = OT.SALARY.HOURLY_WAGE;
    expect(s.baseOTLine).toBe(Math.floor(27.25 * w * 1.25));
    expect(s.sundayLine).toBe(Math.floor(23 * w * 0.10));
  });

  it('handles empty list', () => {
    expect(OT.calcMonthlySummary([]).gross).toBe(0);
    expect(OT.calcMonthlySummary(null).gross).toBe(0);
  });
});

describe('calcTakeHomeDelta', () => {
  it('returns 0 take-home for 0 gross delta', () => {
    const r = OT.calcTakeHomeDelta(0, {}, 0);
    expect(r.takeHomeDelta || 0).toBe(0);
  });

  it('take-home is positive and less than gross (taxes apply)', () => {
    // currentMonthOtGross beyond the 10h fixed-allowance coverage
    const r = OT.calcTakeHomeDelta(10000, {}, 60000);
    expect(r.takeHomeDelta).toBeGreaterThan(0);
    expect(r.takeHomeDelta).toBeLessThan(10000);
  });

  it('OT within fixed-allowance coverage adds no take-home', () => {
    const r = OT.calcTakeHomeDelta(10000, {}, 0);
    expect(r.takeHomeDelta).toBe(0);
  });
});

describe('payrollChangeWarnings', () => {
  it('flags June resident-tax and October standard-remuneration revisions', () => {
    const w = OT.payrollChangeWarnings('2026-05', '2026-10');
    expect(w.map(x => x.code)).toContain('resident-tax-revision');
    expect(w.map(x => x.code)).toContain('standard-remuneration-revision');
  });
  it('no warning when baseline is after the boundaries', () => {
    expect(OT.payrollChangeWarnings('2026-11', '2026-12')).toEqual([]);
    expect(OT.payrollChangeWarnings('2026-12', '2027-01')).toEqual([]);
  });
  it('flags April insurance-rate revision', () => {
    const w = OT.payrollChangeWarnings('2027-01', '2027-04');
    expect(w.map(x => x.code)).toEqual(['insurance-rate-revision']);
  });
});

describe('auto-projection of annual revisions', () => {
  const slip = (month, gross, extra = {}) => ({ month, bonus: false, gross, ...extra });
  it('standard remuneration from Apr–Jun average （定時決定）', () => {
    const slips = [slip('2026-04', 392673), slip('2026-05', 336566), slip('2026-06', 429798)];
    const p = OT.predictStandardRemuneration(slips, 2026);
    expect(p.standard).toBe(380000); // actual Oct 2026 payslip
    expect(p.health).toBe(18050);
    expect(p.welfare).toBe(34770);
    expect(OT.predictStandardRemuneration(slips.slice(0, 2), 2026)).toBeNull();
  });
  it('resident tax from prior-year income, June carries remainder', () => {
    // 2025: monthly gross ¥3,791,398 + bonuses ¥275,000 + ¥502,500,
    // social insurance ¥597,890 → actual FY2026 ¥222,700 (Jun 19,200 / 18,500)
    const slips = [];
    const grosses = [337606,359329,295649,270000,270000,272000,270000,270000,295408,336428,401136,413842];
    const ins = [38166,38296,37914,37625,37625,43196,43185,43185,43325,40770,41126,41196];
    grosses.forEach((g, i) => slips.push(slip(`2025-${String(i + 1).padStart(2, '0')}`, g,
      { deductions: { insurance_total: ins[i] } })));
    slips.push({ month: '2025-07', bonus: true, gross: 275000, deductions: { insurance_total: 39739 } });
    slips.push({ month: '2025-12', bonus: true, gross: 502500, deductions: { insurance_total: 72542 } });
    const p = OT.predictResidentTax(slips, 2026);
    expect(p.annual).toBe(222700);
    expect(p.june).toBe(19200);
    expect(p.regular).toBe(18500);
  });
  it('autoProjectDeductions only overrides stale amounts', () => {
    const slips = [slip('2026-04', 392673), slip('2026-05', 336566), slip('2026-06', 429798),
      slip('2026-09', 291791, { contract: { standard_insurance: 280000 }, deductions: { resident_tax: 18500 } })];
    const proj = OT.autoProjectDeductions(slips, '2026-10');
    expect(proj.standardInsurance).toBe(380000);
    expect(proj.health).toBe(18050);
  });
});
