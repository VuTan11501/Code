// Unit tests for lost-OT detection (docs/js/timesheet.js).
// These functions diagnose the original "May payslip wrong" bug — getting
// them wrong silently underreports lost yen.
import { describe, it, expect, beforeAll } from 'vitest';
import { loadDocsScripts } from './_loader.mjs';

let ctx;
beforeAll(() => {
  // ot-salary.js MUST load first because timesheet's yen helpers read window.OT_SALARY.
  ctx = loadDocsScripts(['ot-salary.js', 'timesheet.js']);
});

function getFn(name) {
  // The script-mode files declare functions as global `function _foo() {}`.
  // In a vm context these become bindings on the context's global object, so
  // we eval the name to retrieve the reference.
  // eslint-disable-next-line no-new-func
  return ctx[name];
}

describe('_hhmmToMin', () => {
  let fn;
  beforeAll(() => { fn = getFn('_hhmmToMin'); });

  it('parses standard HH:MM', () => {
    expect(fn('00:00')).toBe(0);
    expect(fn('01:30')).toBe(90);
    expect(fn('10:00')).toBe(600);
    expect(fn('236:12')).toBe(236 * 60 + 12); // monthly aggregate
  });

  it('parses negative HH:MM', () => {
    expect(fn('-01:30')).toBe(-90);
  });

  it('returns 0 for falsy/invalid', () => {
    expect(fn('')).toBe(0);
    expect(fn(null)).toBe(0);
    expect(fn(undefined)).toBe(0);
    expect(fn('abc')).toBe(0);
    expect(fn('1:2')).toBe(0); // missing zero-pad on minutes
  });
});

describe('_calcLostForDay', () => {
  let fn;
  beforeAll(() => { fn = getFn('_calcLostForDay'); });

  it('returns 0 lost when actual presence meets expected (std 8h + OT)', () => {
    // Weekday: expected = 8h std + 3h OT = 11h. Actual 11h → no shortfall.
    const r = fn({ date: '2020-01-01', otRequest: '03:00', actualWorking: '11:00' });
    expect(r.lostMin).toBe(0);
  });

  it('returns 0 within tolerance (<= 5 min)', () => {
    // 11h expected, 10:55 actual → 5min gap → within tolerance.
    const r = fn({ date: '2020-01-01', otRequest: '03:00', actualWorking: '10:55' });
    expect(r.lostMin).toBe(0);
  });

  it('flags lost minutes when presence is short by more than tolerance', () => {
    // Weekday expected 11h, actual 10h → 60min short, capped at OT request.
    const r = fn({ date: '2020-01-01', otRequest: '03:00', actualWorking: '10:00' });
    expect(r.lostMin).toBe(60);
    expect(r.sundayLostMin).toBe(0);
  });

  it('applies sunday flag to entire lost block', () => {
    // Sunday: std=0, expected = 4h OT. Actual 1h → 3h (180min) lost, all Sunday.
    const r = fn({ date: '2020-01-05', isSunday: true, otRequest: '04:00', actualWorking: '01:00' });
    expect(r.lostMin).toBe(180);
    expect(r.sundayLostMin).toBe(180);
  });

  it('computes night-lost portion from per-day midnight numbers', () => {
    // Weekday expected 11h, actual 9h → 2h lost. Requested 2h midnight, got 0 →
    // night-lost = 2h (capped by the overall lost amount).
    const r = fn({
      date: '2020-01-01', otRequest: '03:00', actualWorking: '09:00',
      otRequestMidNum: 2, actualMidNum: 0,
    });
    expect(r.lostMin).toBe(120);
    expect(r.nightLostMin).toBe(120);
  });

  it('skips future dates entirely', () => {
    const r = fn({ date: '9999-12-31', otRequest: '03:00', otNormal: '00:00' });
    expect(r.lostMin).toBe(0);
  });

  it('returns 0 if no request', () => {
    const r = fn({ date: '2020-01-01', otRequest: '00:00', otNormal: '00:00' });
    expect(r.lostMin).toBe(0);
  });
});

describe('_lostYenFromTotals', () => {
  let fn;
  beforeAll(() => { fn = getFn('_lostYenFromTotals'); });

  it('returns 0 for empty totals', () => {
    expect(fn(null)).toBe(0);
    expect(fn({ lostMin: 0, sundayLostMin: 0, nightLostMin: 0 })).toBe(0);
  });

  it('uses 125% base rate for weekday lost', () => {
    // 60 min weekday lost, no sunday, no night
    const yen = fn({ lostMin: 60, sundayLostMin: 0, nightLostMin: 0 });
    const expected = Math.floor(1 * 1563 * 1.25); // ¥1,953
    expect(yen).toBe(expected);
  });

  it('adds sunday +10% and night +25% on top of base 125%', () => {
    // 120 min lost, all sunday, 60 min night
    const yen = fn({ lostMin: 120, sundayLostMin: 120, nightLostMin: 60 });
    const base   = Math.floor(2 * 1563 * 1.25);
    const sunday = Math.floor(2 * 1563 * 0.10);
    const night  = Math.floor(1 * 1563 * 0.25);
    expect(yen).toBe(base + sunday + night);
  });
});

// ─── Working Time Change: side-aware suggestion (2026-12-06 regression) ────
// The old flow suggested `checkout + lostMin` blindly, fabricating an 08:01
// checkout for a shift that started at 18:00. These lock the new behaviour.

describe('_wtcAnalyzeDay', () => {
  let fn;
  beforeAll(() => { fn = getFn('_wtcAnalyzeDay'); });

  it('Dec-6 scenario: decomposes gap per side and suggests request-aligned punches', () => {
    // OT request 18:00 → 03:15 (+1d); punches 21:46 → 03:01 (+1d)
    const r = fn(
      { in: '21:46', out: '03:01' },
      { start: '18:00', end: '03:15' },
    );
    expect(r.inGap).toBe(226);   // 3:46 late in
    expect(r.outGap).toBe(14);   // 0:14 early out
    expect(r.side).toBe('both'); // both exceed the 5-min tolerance
    expect(r.outCross).toBe(true);
    expect(r.sugIn).toBe('18:00');
    expect(r.sugOut).toBe('03:15');
    expect(r.sugOutNextDay).toBe(true);
  });

  it('flags only the check-in side when checkout covers the request', () => {
    const r = fn(
      { in: '22:00', out: '03:20' },
      { start: '18:00', end: '03:15' },
    );
    expect(r.inGap).toBe(240);
    expect(r.outGap).toBe(0);
    expect(r.side).toBe('in');
    expect(r.sugIn).toBe('18:00');
  });

  it('flags only the check-out side when check-in covers the request', () => {
    const r = fn(
      { in: '17:50', out: '02:30' },
      { start: '18:00', end: '03:15' },
    );
    expect(r.inGap).toBe(0);
    expect(r.outGap).toBe(45);
    expect(r.side).toBe('out');
    expect(r.sugOut).toBe('03:15');
    expect(r.sugOutNextDay).toBe(true);
  });

  it('side=none when punches within tolerance of the request', () => {
    const r = fn(
      { in: '18:02', out: '03:13' },
      { start: '18:00', end: '03:15' },
    );
    expect(r.side).toBe('none');
  });

  it('handles a same-day request (no midnight crossing)', () => {
    const r = fn(
      { in: '18:00', out: '22:00' },
      { start: '18:00', end: '23:00' },
    );
    expect(r.reqCross).toBe(false);
    expect(r.outGap).toBe(60);
    expect(r.side).toBe('out');
    expect(r.sugOut).toBe('23:00');
    expect(r.sugOutNextDay).toBe(false);
  });

  it('returns null without a usable request or without punches', () => {
    expect(fn({ in: '21:46', out: '03:01' }, null)).toBeNull();
    expect(fn({ in: '21:46', out: '03:01' }, { start: '', end: '' })).toBeNull();
    expect(fn({ in: '', out: '' }, { start: '18:00', end: '03:15' })).toBeNull();
  });
});

describe('_wtcFallbackSuggestion', () => {
  let fn;
  beforeAll(() => { fn = getFn('_wtcFallbackSuggestion'); });

  it('extends a +1d punch into the next day correctly (old bug: 08:01 same-day)', () => {
    // out 03:01 (+1d) + 5:00 lost → 08:01 of the NEXT day, not same-day
    const r = fn({ in: '21:46', out: '03:01' }, { lostMin: 300 });
    expect(r.time).toBe('08:01');
    expect(r.nextDay).toBe(true);
  });

  it('stays same-day when the extension does not cross midnight', () => {
    const r = fn({ in: '09:00', out: '17:00' }, { lostMin: 60 });
    expect(r.time).toBe('18:00');
    expect(r.nextDay).toBe(false);
  });

  it('rolls a late same-day punch into the next day', () => {
    const r = fn({ in: '20:00', out: '23:30' }, { lostMin: 60 });
    expect(r.time).toBe('00:30');
    expect(r.nextDay).toBe(true);
  });
});

describe('_wtcPreviewCalc', () => {
  let fn;
  beforeAll(() => { fn = getFn('_wtcPreviewCalc'); });

  const base = {
    originalIn: '21:46', originalInAbs: 21 * 60 + 46,
    originalOutAbs: 3 * 60 + 1 + 1440,
    breakMin: 60, recognizedMin: 4 * 60 + 15,
    gapMin: 300, gapYen: 10549,
  };

  it('recomputes impact from the entered times (not the static gap)', () => {
    const calc = fn(base, '18:00', '03:15', true);
    // span 18:00→03:15+1d = 555 min, minus 60 break = 495 recognized
    expect(calc.newRecognizedMin).toBe(495);
    expect(calc.recoveredMin).toBe(495 - 255); // 240
    expect(calc.estYen).toBe(Math.floor(10549 * 240 / 300));
    expect(calc.startChanged).toBe(true);
  });

  it('keeps the original check-in when the field is left empty', () => {
    const calc = fn(base, '', '03:15', true);
    expect(calc.newInHhmm).toBe('21:46');
    expect(calc.startChanged).toBe(false);
    // span 21:46→03:15+1d = 329, minus break = 269 recognized
    expect(calc.newRecognizedMin).toBe(269);
  });

  it('never estimates negative yen', () => {
    const calc = fn(base, '22:00', '03:01', true);
    expect(calc.recoveredMin).toBeLessThan(0);
    expect(calc.estYen).toBe(0);
  });
});

describe('validateWorkingTimeChange', () => {
  let fn;
  beforeAll(() => { fn = getFn('validateWorkingTimeChange'); });

  const daysAgo = (n) => new Date(Date.now() - n * 86400000).toISOString().slice(0, 10);

  it('rejects a checkout that lands before the check-in (the 08:01 bug class)', () => {
    const { errors } = fn(daysAgo(1), '', '08:01', false, { originalInAbs: 18 * 60 });
    expect(errors.join(' ')).toMatch(/after check-in/);
  });

  it('accepts a next-day checkout after a same-day check-in', () => {
    const { errors } = fn(daysAgo(1), '', '03:15', true, { originalInAbs: 18 * 60 });
    expect(errors).toHaveLength(0);
  });

  it('allows backdated fixes up to ~2 months with a warning (old rule blocked these)', () => {
    const { errors, warnings } = fn(daysAgo(30), '', '03:15', true, { originalInAbs: 18 * 60 });
    expect(errors).toHaveLength(0);
    expect(warnings.join(' ')).toMatch(/Backdated/);
  });

  it('blocks dates far outside any payroll cycle', () => {
    const { errors } = fn(daysAgo(100), '', '03:15', true, { originalInAbs: 18 * 60 });
    expect(errors.join(' ')).toMatch(/2 months/);
  });

  it('rejects malformed times', () => {
    expect(fn(daysAgo(1), '', '8:1', false, { originalInAbs: 0 }).errors.length).toBeGreaterThan(0);
    expect(fn(daysAgo(1), '25:00', '03:15', true, { originalInAbs: 0 }).errors.length).toBeGreaterThan(0);
  });
});
