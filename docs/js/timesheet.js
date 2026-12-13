// ═══════════════════════════════════════════════════
//  TIMESHEET VIEWER + LOST-OT DETECTOR
//  Reads `timesheet-history.json` from Gist (populated by
//  .github/workflows/timesheet-fetch.yml). Highlights days where actual
//  recognized working time < OT request → flags "lost OT yen" so user
//  can submit a Working Time Change request before payroll cutoff.
// ═══════════════════════════════════════════════════
const TS_FILE = 'timesheet-history.json';
const TS_FETCH_WF = 'timesheet-fetch.yml';
const PAYSLIP_FETCH_WF = 'payslip-fetch.yml';
const TS_ACTION_WF = 'timesheet-action.yml';

// Tolerance: anything ≤ this is "rounding noise", not a real loss.
// DokoKin rounds to the minute; 5 min covers minor clock drift.
const LOST_OT_TOLERANCE_MIN = 5;

let _tsState = {
  initialized: false,
  months: {},          // { "YYYY-MM": {fetched_at, summary, details:[...]} }
  account: '',
  updatedAt: '',
  viewYear: null,
  viewMonth: null,     // 0-indexed
  calculatedKey: null, // month key with a successful Calculate this session (gates Save Draft)
};

// ─── Init ───────────────────────────────────────────
function initTimesheetPage() {
  if (!_tsState.initialized) {
    _tsState.initialized = true;
    // Adopt shared month from UIKit if available (ux-x4)
    if (typeof UIKit !== 'undefined' && typeof UIKit.getSharedMonth === 'function') {
      const shared = UIKit.getSharedMonth();
      if (shared && /^\d{4}-\d{2}$/.test(shared)) {
        const [sy, sm] = shared.split('-').map(Number);
        _tsState.viewYear = sy;
        _tsState.viewMonth = sm - 1;
      } else {
        const now = jstNow();
        _tsState.viewYear = now.getFullYear();
        _tsState.viewMonth = now.getMonth();
      }
    } else {
      const now = jstNow();
      _tsState.viewYear = now.getFullYear();
      _tsState.viewMonth = now.getMonth();
    }
  }
  loadTimesheetData();
}

async function loadTimesheetData(opts) {
  const isManual = !!(opts && opts.refresh);
  const tableBody = document.getElementById('tsTableBody');
  const summaryEl = document.getElementById('tsSummary');
  if (!Object.keys(_tsState.months).length) {
    if (summaryEl) summaryEl.innerHTML = _tsSummarySkeleton();
    if (tableBody) tableBody.innerHTML = _tsTableSkeleton(8);
  }
  const refreshBtn = document.getElementById('tsRefreshBtn');
  if (isManual && refreshBtn) refreshBtn.classList.add('is-loading');
  try {
    // Timesheet file lives in the timesheet shard.
    const tsGist = await apiFetch(`/gists/${GIST_ID_TIMESHEET}`);
    const f = tsGist.files && tsGist.files[TS_FILE];
    let content = (f && f.content) || '';
    // GitHub truncates large file content in the Gist JSON response (~240KB).
    // Fall back to raw_url for the full body.
    if (f && f.truncated && f.raw_url) {
      try {
        const r = await fetch(f.raw_url, { cache: 'no-store' });
        if (r.ok) content = await r.text();
      } catch { /* keep truncated content as last resort */ }
    }
    let raw = null;
    if (content) {
      try { raw = JSON.parse(content); }
      catch { raw = null; }
    }
    if (raw && typeof raw === 'object' && raw.months) {
      _tsState.months = raw.months || {};
      _tsState.account = raw.account || '';
      _tsState.updatedAt = raw.updated_at || '';
    } else {
      _tsState.months = {};
    }
    // Also load payslip history (used to render Salary chip with real or
    // estimated net take-home). Payslip lives in its own shard (which may
    // alias to the main gist when not configured separately).
    _tsState.payslips = [];
    const payGist = (GIST_ID_PAYSLIP === GIST_ID_TIMESHEET)
      ? tsGist
      : await apiFetch(`/gists/${GIST_ID_PAYSLIP}`);
    const payFile = payGist.files && payGist.files['payslip-history.json'];
    if (payFile) {
      let payContent = payFile.content || '';
      if (payFile.truncated && payFile.raw_url) {
        try {
          const r = await fetch(payFile.raw_url, { cache: 'no-store' });
          if (r.ok) payContent = await r.text();
        } catch { /* ignore */ }
      }
      if (payContent) {
        try {
          const parsed = JSON.parse(payContent) || {};
          _tsState.payslips = Array.isArray(parsed.payslips) ? parsed.payslips : [];
        } catch { /* ignore */ }
      }
    }
    renderTimesheet();
  } catch (e) {
    if (summaryEl) summaryEl.innerHTML =
      `<div class="empty text-destructive text-sm p-5 text-center">Failed to load: ${e.message}</div>`;
    if (tableBody) tableBody.innerHTML =
      `<tr><td colspan="12" class="text-center text-destructive py-6">Failed: ${e.message}</td></tr>`;
  } finally {
    if (refreshBtn) refreshBtn.classList.remove('is-loading');
  }
}

// ─── Navigation ─────────────────────────────────────
function tsNavMonth(delta) {
  let y = _tsState.viewYear;
  let m = _tsState.viewMonth + delta;
  while (m < 0) { m += 12; y -= 1; }
  while (m > 11) { m -= 12; y += 1; }
  _tsState.viewYear = y;
  _tsState.viewMonth = m;
  // ux-x4: broadcast month change
  if (typeof UIKit !== 'undefined' && typeof UIKit.setSharedMonth === 'function') {
    UIKit.setSharedMonth(`${y}-${String(m + 1).padStart(2, '0')}`);
  }
  renderTimesheet();
}

function tsGoToday() {
  const now = jstNow();
  _tsState.viewYear = now.getFullYear();
  _tsState.viewMonth = now.getMonth();
  // ux-x4: broadcast month change
  if (typeof UIKit !== 'undefined' && typeof UIKit.setSharedMonth === 'function') {
    UIKit.setSharedMonth(`${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}`);
  }
  renderTimesheet();
}

// ─── Helpers ────────────────────────────────────────
function _tsKey() {
  return `${_tsState.viewYear}-${String(_tsState.viewMonth + 1).padStart(2, '0')}`;
}

// Save Draft is gated behind a successful Calculate for the *currently
// viewed* month (mirrors DokoKin's own Calculate → Save Draft flow).
function _refreshSaveDraftState() {
  const btn = document.getElementById('tsSaveDraftBtn');
  if (!btn) return;
  const ready = _tsState.calculatedKey === _tsKey();
  btn.disabled = !ready;
  btn.setAttribute('data-tooltip', ready
    ? 'Calculate then save month as Draft (一時保存) on DokoKin — does NOT submit'
    : 'Bấm Calculate trước để bật Save Draft');
}

// "HH:MM" → minutes. Returns 0 for falsy/invalid.
function _hhmmToMin(s) {
  if (!s || typeof s !== 'string') return 0;
  const m = s.match(/^(-?)(\d{1,3}):(\d{2})$/);
  if (!m) return 0;
  const sign = m[1] === '-' ? -1 : 1;
  return sign * (parseInt(m[2], 10) * 60 + parseInt(m[3], 10));
}

function _minToHhmm(min) {
  const sign = min < 0 ? '-' : '';
  const a = Math.abs(Math.round(min));
  const h = Math.floor(a / 60);
  const mm = a % 60;
  return `${sign}${String(h).padStart(2, '0')}:${String(mm).padStart(2, '0')}`;
}

// Lost-OT for one day: requested OT minutes that did NOT get worked
// (the user wasn't physically present long enough to cover the OT span).
// Returns: { lostMin, sundayLostMin, nightLostMin }
//
// **Design (rewritten 2026-05-29 evening):** Lost detection is now purely
// presence-based. It compares `actualWorking` (physical clock-in/out span
// minus breaks) against `workingHours` (expected total = standard + OT
// request, per DokoKin). If presence covers expected within tolerance →
// not lost.
//
// We deliberately ignore credit fields (`otNormal/otSat/otSun`) and the
// `hasUnapprovedOT` flag for the lost-vs-OK decision:
//   • Credit only appears after manager approval + nightly batch. A day
//     worked yesterday with credit=0 is NOT lost — it's awaiting approval,
//     and approval is paperwork, not work that can be "missed".
//   • The lost concept exists to catch the case where auto-checkout fires
//     before the planned OT end-time, cutting presence short. That's
//     entirely a presence (in/out) issue, independent of approval.
//
// Premium math (Sunday +10%, Night +25%) is applied when we DO call it
// lost, using the requested midnight portion as an upper bound.
function _calcLostForDay(d) {
  const req = _hhmmToMin(d.otRequest);
  if (req <= 0) return { lostMin: 0, sundayLostMin: 0, nightLostMin: 0 };
  // Skip future dates: OT for days that haven't happened yet can't be "lost".
  if (d.date) {
    const today = new Date();
    const todayKey = `${today.getFullYear()}-${String(today.getMonth()+1).padStart(2,'0')}-${String(today.getDate()).padStart(2,'0')}`;
    if (d.date > todayKey) return { lostMin: 0, sundayLostMin: 0, nightLostMin: 0 };
  }

  const actualWorkMin = _hhmmToMin(d.actualWorking);
  // Expected total presence the user planned to put in:
  //   standard hours (8h on weekdays, 0h on Sat/Sun/holidays) + OT request.
  //
  // We cannot use d.workingHours from DokoKin here — it reflects what was
  // ACTUALLY counted (≈ actualWorking minus breaks), NOT what was planned.
  // Comparing actualWorking to workingHours would always be ~zero and
  // hide every Lost case (e.g. 05-17 Sun: workingHours=actualWorking=10:32
  // even though the user requested 12h of OT and was 1:28 short).
  const stdMin = (d.isSunday || d.isSaturday || d.isHoliday) ? 0 : (8 * 60);
  const expected = stdMin + req;

  const gap = expected - actualWorkMin;
  if (gap <= LOST_OT_TOLERANCE_MIN) {
    return { lostMin: 0, sundayLostMin: 0, nightLostMin: 0 };
  }
  // Cap lost minutes at the requested OT amount — presence shortfall
  // beyond the OT portion is missing standard hours, not lost OT.
  const lostMin = Math.min(gap, req);

  const reqMidMin    = Math.round((d.otRequestMidNum || 0) * 60);
  const actualMidMin = Math.round((d.actualMidNum    || 0) * 60);
  const midGap       = Math.max(0, reqMidMin - actualMidMin);
  const nightLostMin = Math.min(lostMin, midGap || reqMidMin);
  const sundayLostMin = d.isSunday ? lostMin : 0;
  return { lostMin, sundayLostMin, nightLostMin };
}

// Back-compat shim for any callers still using the old signature.
function _calcLostMinForDay(d) { return _calcLostForDay(d).lostMin; }

// Yen value of one day's lost OT — applies same 3-line formula as
// OT_SALARY.calcMonthlySummary: base 125% + Sunday +10% + Night +25%.
function _lostYenFromDay(parts) {
  if (!parts || !parts.lostMin || !window.OT_SALARY) return 0;
  const S = window.OT_SALARY.SALARY;
  const w = S.HOURLY_WAGE;
  const baseLine   = Math.floor((parts.lostMin       / 60) * w * S.OT_BASE_RATE);
  const sundayLine = Math.floor((parts.sundayLostMin / 60) * w * S.SUNDAY_PREMIUM);
  const nightLine  = Math.floor((parts.nightLostMin  / 60) * w * S.NIGHT_PREMIUM);
  return baseLine + sundayLine + nightLine;
}

// Aggregate yen for whole-month totals (matches payslip line-level floor math).
function _lostYenFromTotals(t) {
  if (!t || !window.OT_SALARY) return 0;
  const S = window.OT_SALARY.SALARY;
  const w = S.HOURLY_WAGE;
  return Math.floor((t.lostMin       / 60) * w * S.OT_BASE_RATE)
       + Math.floor((t.sundayLostMin / 60) * w * S.SUNDAY_PREMIUM)
       + Math.floor((t.nightLostMin  / 60) * w * S.NIGHT_PREMIUM);
}

// ─── Render ─────────────────────────────────────────
function renderTimesheet() {
  const monthLabel = document.getElementById('tsMonthLabel');
  if (monthLabel) {
    const monthNames = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
    monthLabel.textContent =
      `${monthNames[_tsState.viewMonth]} ${_tsState.viewYear}`;
  }
  const key = _tsKey();
  const snap = _tsState.months[key];
  const summaryEl = document.getElementById('tsSummary');
  const tableBody = document.getElementById('tsTableBody');
  const updEl = document.getElementById('tsUpdatedAt');
  if (updEl) {
    updEl.textContent = _tsState.updatedAt
      ? `Synced ${_tsState.updatedAt.replace('T', ' ').slice(0, 16)} JST`
      : '';
  }
  _refreshSaveDraftState();

  if (!snap) {
    if (summaryEl) summaryEl.innerHTML = `
      <div class="card bg-card border border-border rounded-lg p-6 text-center">
        <div class="text-base font-semibold mb-1">No timesheet data for ${key}</div>
        <div class="text-sm text-muted-foreground mb-4">Pull the latest from DokoKin to see your recognized hours and lost OT.</div>
        <div class="flex gap-2 justify-center flex-wrap">
          <button class="btn primary" onclick="syncTimesheetFromDokoKin && syncTimesheetFromDokoKin()">
            <span data-icon="sparkles" data-size="14"></span> Quick sync (6mo)
          </button>
          <button class="btn btn-outline sm" onclick="syncTimesheetFullBackfill && syncTimesheetFullBackfill()">
            <span data-icon="refresh" data-size="14"></span> Full backfill (24mo)
          </button>
        </div>
      </div>`;
    if (tableBody) tableBody.innerHTML =
      `<tr><td colspan="12" class="text-center text-muted-foreground py-8">No data yet — tap <strong>Sync DokoKin</strong> above to fetch.</td></tr>`;
    // Re-render any newly-inserted data-icon spans
    if (typeof renderIcons === 'function') renderIcons();
    return;
  }

  // Compute lost-OT
  const details = Array.isArray(snap.details) ? snap.details : [];
  const totals = { lostMin: 0, sundayLostMin: 0, nightLostMin: 0 };
  const lostDays = [];
  for (const d of details) {
    const parts = _calcLostForDay(d);
    if (parts.lostMin > 0) {
      totals.lostMin       += parts.lostMin;
      totals.sundayLostMin += parts.sundayLostMin;
      totals.nightLostMin  += parts.nightLostMin;
      lostDays.push({ ...d, ...parts });
    }
  }
  const totalLostYen = _lostYenFromTotals(totals);

  // ── Summary card ──
  const s = snap.summary || {};
  // API doesn't always populate displayTotalOTHours — compute from weekday+Sat+Sun.
  const totalOTMin = _hhmmToMin(s.displayOvertimeHours)
                   + _hhmmToMin(s.displayHolidayOvertimeHours)
                   + _hhmmToMin(s.displaySundayOvertimeHours);
  const totalOT = totalOTMin > 0 ? _minToHhmm(totalOTMin) : (s.displayTotalOTHours || '—');

  // "Billable extra" OT = total OT minus the 10h baseline already covered by
  // the ¥20,000/month fixed allowance. If the result is ≤ 0, no extra is
  // being paid above the fixed amount yet.
  let totalOTSecondary = '';
  if (totalOTMin > 0) {
    const FIXED_BASE_MIN = 10 * 60;  // round 10h baseline (per user preference)
    const billableMin = totalOTMin - FIXED_BASE_MIN;
    const billableLabel = billableMin > 0 ? _minToHhmm(billableMin) : `−${_minToHhmm(-billableMin)}`;
    const tip = `Billable extra OT = total OT − 10h (fixed allowance baseline ¥20,000/month). `
              + (billableMin > 0
                  ? `You're ${billableLabel} above 10h → extra paid line on payslip.`
                  : `You're still under 10h — no extra paid OT line this month.`);
    totalOTSecondary = `<span class="ts-chip-aux tooltip-trigger" data-tooltip="${tip.replace(/"/g,'&quot;')}">${billableLabel}</span>`;
  }

  const chips = [
    ['Working hours', s.displayTotalWorkingHours || '—'],
    ['Actual', s.displayTotalActualWorkingTime || '—'],
    ['OT request', s.displayOTRequestHours || '—'],
    ['OT total', totalOT, totalOTSecondary],
    ['OT weekday', s.displayOvertimeHours || '—'],
    ['OT midnight', s.displayNightWorkingHours || '—'],
    ['OT Sat/Hol', s.displayHolidayOvertimeHours || '—'],
    ['OT Sun', s.displaySundayOvertimeHours || '—'],
  ];

  // ── Salary chip (mirrors ot-planner.js Net take-home pattern) ──
  // Computes OT gross from the recognized hours, then either uses the actual
  // payslip if present, or estimates from the latest baseline payslip.
  if (window.OT_SALARY) {
    const SAL = window.OT_SALARY.SALARY;
    const w = SAL.HOURLY_WAGE;
    const totalH  = totalOTMin / 60;
    const sundayH = _hhmmToMin(s.displaySundayOvertimeHours) / 60;
    const nightH  = _hhmmToMin(s.displayNightWorkingHours) / 60;
    const baseOTLine   = Math.floor(totalH  * w * SAL.OT_BASE_RATE);
    const sundayLine   = Math.floor(sundayH * w * SAL.SUNDAY_PREMIUM);
    const nightLine    = Math.floor(nightH  * w * SAL.NIGHT_PREMIUM);
    // Keep OT gross variable-only here. calcFullMonthEstimate already includes
    // fixed_allowance inside contract gross, so adding it again would double-count.
    const otGross      = baseOTLine + sundayLine + nightLine;
    const F = window.OT_SALARY.formatYen;

    const realSlip = window.OT_SALARY.findPayslipForWorkMonth(_tsState.payslips, key);
    const baseline = window.OT_SALARY.pickBaselineForWorkMonth(_tsState.payslips, key);
    const eyeIcon = (window.ICON ? window.ICON('eye', 14) : '👁');

    let salaryVal, salaryExtras = '';
    if (realSlip && realSlip.take_home != null) {
      const eyeBtn = `<button type="button" class="ts-chip-eye ot-takehome-clickable" data-payslip-month="${key}" aria-label="View payslip detail">${eyeIcon}</button>`;
      salaryVal = `${F(realSlip.take_home)} <span class="ts-chip-badge ts-chip-badge-actual">act.</span>`;
      salaryExtras = eyeBtn;
    } else if (baseline) {
      const est = window.OT_SALARY.calcFullMonthEstimate(otGross, baseline, { basicSalaryIndex: 1.0 });
      const eyeBtn = `<button type="button" class="ts-chip-eye ot-takehome-clickable" data-payslip-month="${key}" data-payslip-estimate="1" aria-label="View payslip estimate">${eyeIcon}</button>`;
      salaryVal = `${F(est.takeHome)} <span class="ts-chip-badge">est.</span>`;
      salaryExtras = eyeBtn;
    } else {
      salaryVal = `${F(otGross)} <span class="ts-chip-badge">OT gross</span>`;
    }
    chips.push(['Salary', { html: salaryVal, cls: 'ts-chip-salary', extras: salaryExtras }]);
  }

  let chipsHtml = '';
  for (const c of chips) {
    const label = c[0];
    const val = c[1];
    const aux = c[2] || '';
    if (val && typeof val === 'object') {
      const tipRaw = typeof val.tip === 'string' ? val.tip.trim() : '';
      const tip = tipRaw.replace(/"/g, '&quot;');
      const tooltipCls = tipRaw ? ' tooltip-trigger' : '';
      const tooltipAttr = tipRaw ? ` data-tooltip="${tip}"` : '';
      const extras = val.extras ? `<div class="ts-chip-label-extras">${val.extras}</div>` : '';
      chipsHtml += `
        <div class="ts-chip ${val.cls || ''}${tooltipCls}"${tooltipAttr}>
          <div class="ts-chip-label-row">
            <div class="ts-chip-label">${label}</div>
            ${extras}
          </div>
          <div class="ts-chip-value">${val.html}</div>
        </div>`;
    } else {
      chipsHtml += `
        <div class="ts-chip">
          <div class="ts-chip-label">${label}</div>
          <div class="ts-chip-value">${val}${aux}</div>
        </div>`;
    }
  }

  let lostHtml = '';
  if (totals.lostMin > 0) {
    const yen = '¥' + totalLostYen.toLocaleString('en-US');
    const hhmm = _minToHhmm(totals.lostMin);
    const premiumNote = [];
    if (totals.sundayLostMin > 0) premiumNote.push(`Sun ${_minToHhmm(totals.sundayLostMin)} +10%`);
    if (totals.nightLostMin > 0)  premiumNote.push(`Night ${_minToHhmm(totals.nightLostMin)} +25%`);
    const noteHtml = premiumNote.length
      ? `<div class="ts-lost-sub" style="opacity:.75;font-size:.8em">incl. ${premiumNote.join(' · ')}</div>`
      : '';
    lostHtml = `
      <div class="ts-lost-card" role="alert">
        <div class="ts-lost-head">
          <span class="ts-lost-icon">⚠️</span>
          <div>
            <div class="ts-lost-title">Lost OT detected — ${lostDays.length} day${lostDays.length > 1 ? 's' : ''}</div>
            <div class="ts-lost-sub">${hhmm} requested but not recognized → <strong>${yen}</strong> gross (est.)</div>
            ${noteHtml}
          </div>
        </div>
        <div class="ts-lost-hint">
          Likely cause: checkin late or checkout early vs OT request.
          Fix via DokoKin → <em>勤務時間変更</em> (Working time change) before payroll cutoff.
        </div>
      </div>`;
  }

  if (summaryEl) {
    summaryEl.innerHTML = `
      ${lostHtml}
      <div class="ts-summary-grid">${chipsHtml}</div>`;
    summaryEl.querySelectorAll('.ts-chip-eye').forEach(btn => {
      btn.addEventListener('click', (e) => {
        e.preventDefault();
        e.stopPropagation();
        const month = btn.getAttribute('data-payslip-month');
        const isEstimate = btn.getAttribute('data-payslip-estimate') === '1';
        if (typeof openPayslipDetail === 'function') {
          // Pass this tab's own payslip list — the modal must not depend
          // on the OT tab having loaded _otState first.
          openPayslipDetail(month, isEstimate, _tsState.payslips);
        }
      });
    });
  }

  // ── Per-day table ──
  if (tableBody) {
    if (!details.length) {
      tableBody.innerHTML =
        `<tr><td colspan="12" class="text-center text-muted-foreground py-8">No days</td></tr>`;
    } else {
      let rows = '';
      const today = (() => {
        const n = jstNow();
        return `${n.getFullYear()}-${String(n.getMonth()+1).padStart(2,'0')}-${String(n.getDate()).padStart(2,'0')}`;
      })();
      for (const d of details) {
        const parts = _calcLostForDay(d);
        const lost = parts.lostMin;
        const isLost = lost > 0;
        const isToday = d.date === today;
        const dayClass = d.isSunday ? 'ts-dow-sun'
                       : d.isHoliday ? 'ts-dow-hol'
                       : d.isSaturday ? 'ts-dow-sat' : '';
        const rowClass = [
          isLost ? 'ts-row-lost' : '',
          isToday ? 'ts-row-today' : '',
        ].filter(Boolean).join(' ');
        let deltaCell;
        const isFuture = d.date && d.date > today;
        if (isLost) {
          const dayYen = _lostYenFromDay(parts);
          const reqMin = _hhmmToMin(d.otRequest);
          const stdMin = (d.isSunday || d.isSaturday || d.isHoliday) ? 0 : (8 * 60);
          const expectedHhmm = _minToHhmm(stdMin + reqMin);
          const lines = [
            `Lost ${_minToHhmm(lost)} (≈ ¥${dayYen.toLocaleString('en-US')} gross)`,
            `Check-in/out didn't fully cover the OT request range.`,
            `Requested: ${d.otRequest || '—'} · Worked: ${d.actualWorking || '—'} / Expected: ${expectedHhmm}`,
          ];
          if (parts.sundayLostMin > 0) lines.push(`+10% Sunday on ${_minToHhmm(parts.sundayLostMin)}`);
          if (parts.nightLostMin > 0)  lines.push(`+25% Night on ${_minToHhmm(parts.nightLostMin)}`);
          const tip = lines.join('\n').replace(/"/g, '&quot;');
          // T2: tappable lost-OT cell opens action sheet
          const cellId = `ts-lost-${d.date}`;
          deltaCell = `<td class="ts-cell ts-cell-delta text-destructive font-semibold tooltip-trigger ts-lost-tap" data-tooltip="${tip}" id="${cellId}" data-date="${d.date}">−${_minToHhmm(lost)}</td>`;
        } else if (isFuture && d.otRequest && _hhmmToMin(d.otRequest) > 0) {
          deltaCell = `<td class="ts-cell ts-cell-delta text-muted-foreground tooltip-trigger" data-tooltip="Future date — OT not yet worked, lost status unknown">?</td>`;
        } else {
          deltaCell = (d.otRequest && _hhmmToMin(d.otRequest) > 0)
            ? `<td class="ts-cell ts-cell-delta text-success tooltip-trigger" data-tooltip="Check-in/out covered the OT span ✓">✓</td>`
            : `<td class="ts-cell ts-cell-delta text-muted-foreground">—</td>`;
        }
        const dateLabel = d.date ? d.date.slice(5) : '—';   // MM-DD
        rows += `
          <tr class="${rowClass}">
            <td class="ts-cell ts-cell-date">${dateLabel}</td>
            <td class="ts-cell ${dayClass}">${d.dow || ''}</td>
            <td class="ts-cell">${d.in || ''}</td>
            <td class="ts-cell">${d.out || ''}</td>
            <td class="ts-cell text-muted-foreground">${d.break || ''}</td>
            <td class="ts-cell">${d.actualWorking || ''}</td>
            <td class="ts-cell font-medium">${d.otRequest || ''}</td>
            <td class="ts-cell">${d.otNormal || ''}</td>
            <td class="ts-cell">${d.otMidnight || ''}</td>
            <td class="ts-cell">${d.otSat || ''}</td>
            <td class="ts-cell">${d.otSun || ''}</td>
            ${deltaCell}
          </tr>`;
      }
      tableBody.innerHTML = rows;
      // T2: attach click handlers for lost-OT tappable cells
      tableBody.querySelectorAll('.ts-lost-tap').forEach(cell => {
        cell.style.cursor = 'pointer';
        cell.addEventListener('click', () => _openLostOtSheet(cell.dataset.date, details));
      });
    }
  }

  const countEl = document.getElementById('tsRowCount');
  if (countEl) {
    countEl.textContent = `${details.length} day${details.length > 1 ? 's' : ''}` +
      (lostDays.length ? ` · ${lostDays.length} flagged` : '');
  }
}

// ─── T2: Lost-OT action sheet ───────────────────────
function _openLostOtSheet(date, details) {
  if (typeof UIKit === 'undefined' || typeof UIKit.openSheet !== 'function') return;
  const d = details.find(x => x.date === date);
  if (!d) return;
  const parts = _calcLostForDay(d);
  if (parts.lostMin <= 0) return;

  const dayYen = _lostYenFromDay(parts);
  const reqMin = _hhmmToMin(d.otRequest);
  const stdMin = (d.isSunday || d.isSaturday || d.isHoliday) ? 0 : (8 * 60);
  const expectedHhmm = _minToHhmm(stdMin + reqMin);

  // Determine likely cause
  let cause = '';
  if (!d.out) {
    cause = 'Chưa checkout — phiên làm việc chưa đóng, hệ thống không ghi nhận giờ ra.';
  } else if (!d.in) {
    cause = 'Thiếu checkin — không có giờ vào, không tính được thời gian làm.';
  } else {
    cause = 'Checkout quá sớm so với thời gian OT request. Giờ làm thực tế không đủ cover OT đã đăng ký.';
  }

  let breakdownHtml = `
    <div style="margin-bottom:var(--sp-3)">
      <div style="font-size:var(--fs-sm);color:var(--muted-foreground);margin-bottom:var(--sp-1)">Nguyên nhân</div>
      <div style="font-size:var(--fs-base)">${cause}</div>
    </div>
    <div class="now-strip" style="margin-bottom:var(--sp-3)">
      <div class="now-item"><span style="color:var(--muted-foreground)">OT request</span> <strong>${d.otRequest || '—'}</strong></div>
      <div class="now-item"><span style="color:var(--muted-foreground)">Giờ thực tế</span> <strong>${d.actualWorking || '—'}</strong></div>
      <div class="now-item"><span style="color:var(--muted-foreground)">Cần đạt</span> <strong>${expectedHhmm}</strong></div>
      <div class="now-item"><span style="color:var(--muted-foreground)">CI/CO</span> <strong>${d.in || '?'} → ${d.out || '?'}</strong></div>
    </div>
    <div class="now-strip">
      <div class="now-item"><span style="color:var(--red)">Mất</span> <strong style="color:var(--red)">${_minToHhmm(parts.lostMin)}</strong></div>
      <div class="now-item"><span style="color:var(--red)">≈ Gross</span> <strong style="color:var(--red)">¥${dayYen.toLocaleString('en-US')}</strong></div>
    </div>`;

  if (parts.sundayLostMin > 0 || parts.nightLostMin > 0) {
    let premiums = '';
    if (parts.sundayLostMin > 0) premiums += `<div class="now-item">Sun +10%: ${_minToHhmm(parts.sundayLostMin)}</div>`;
    if (parts.nightLostMin > 0) premiums += `<div class="now-item">Night +25%: ${_minToHhmm(parts.nightLostMin)}</div>`;
    breakdownHtml += `<div class="now-strip" style="margin-top:var(--sp-2)">${premiums}</div>`;
  }

  breakdownHtml += `
    <div style="margin-top:var(--sp-4);padding:var(--sp-3);background:var(--muted);border-radius:var(--radius-md);font-size:var(--fs-sm);color:var(--muted-foreground)">
      💡 Khắc phục: vào DokoKin → 勤務時間変更 (Working time change) để sửa giờ vào/ra cho khớp OT request trước payroll cutoff. Hoặc tạo lịch CO bù trong tab Schedule.
    </div>`;

  UIKit.openSheet({
    title: `OT bị mất — ${date}`,
    className: 'ot-lost-sheet',
    bodyHTML: breakdownHtml,
    actions: [
      { label: 'Hiểu nguyên nhân', variant: 'btn-outline sm', close: true },
      {
        label: '✏️ Tạo Working Time Change',
        variant: 'primary sm',
        close: true,
        onClick: () => {
          // Load the OT request record (start/end) for this date, decompose
          // the gap per side, then open the modal with a comparison + a
          // side-aware pre-fill. Fire-and-forget: errors surface as a toast.
          _findOtRequestForDate(date).then(otReq => {
            const analysis = _wtcAnalyzeDay(d, otReq);
            let suggestion;
            if (analysis) {
              suggestion = (analysis.side === 'none')
                // punches already cover the request — keep them as-is
                ? { time: d.out || '', nextDay: !!analysis.outCross, in: d.in || '' }
                : { time: analysis.sugOut, nextDay: analysis.sugOutNextDay, in: analysis.sugIn };
            } else {
              suggestion = _wtcFallbackSuggestion(d, parts);
            }
            openWorkingTimeChangeModal({
              date,
              day: d,
              otRequest: d.otRequest || '',
              otReq,
              analysis,
              gapMin: parts.lostMin,
              gapYen: dayYen,
              suggestedNewEnd: suggestion.time,
              suggestedNewEndNextDay: suggestion.nextDay,
              suggestedNewStart: suggestion.in || '',
            });
          }).catch(e => {
            if (typeof toast === 'function') toast('⚠ ' + (e && e.message ? e.message : e), 'error');
          });
        },
      },
    ],
  });
}

// ─── Sync (dispatch workflow) ───────────────────────
// Quick sync = recent months only (months_keep=6, fast ~30-60s).
// Full backfill = months_keep=24 (covers the 2-year historical window the
// FJP API exposes; slower, ~2-4 min).
async function syncTimesheetFromDokoKin(opts = {}) {
  const full = !!(opts && opts.full);
  const monthsKeep = full ? '24' : '6';
  const btnId = opts.btnId || (full ? 'tsSyncFullBtn' : 'tsSyncBtn');

  if (!sessionToken) {
    toast('🔒 Unlock first', 'error');
    return;
  }

  const btn = document.getElementById(btnId);
  const orig = btn ? btn.innerHTML : '';
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `${ICON('refresh', 14, 'animate-spin')} ${full ? 'Backfilling…' : 'Pulling…'}`;
  }
  try {
    const res = await fetch(
      `${API}/repos/${OWNER}/${REPO}/actions/workflows/${TS_FETCH_WF}/dispatches`, {
      method: 'POST',
      headers: {
        'Authorization': `Bearer ${sessionToken}`,
        'Accept': 'application/vnd.github+json',
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ ref: 'main', inputs: { months_keep: monthsKeep } }),
    });
    if (res.status !== 204) {
      const body = await res.text().catch(() => '');
      throw new Error(`HTTP ${res.status}${body ? ': ' + body.slice(0, 80) : ''}`);
    }
    toast(full
      ? '☁️ Full backfill dispatched (24mo) — this can take 2-4 min…'
      : '☁️ Pull dispatched — waiting for workflow…');
    await _waitForTimesheetFetchRun(full ? 6 * 60 * 1000 : 3 * 60 * 1000);
    await loadTimesheetData({ refresh: true });
    toast(full ? '✅ Timesheet backfilled (24mo)' : '✅ Timesheet synced', 'success');
  } catch (e) {
    toast(`❌ Sync failed: ${e.message}`, 'error');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = orig;
    }
  }
}

// Convenience: full 24-month backfill (separate button).
async function syncTimesheetFullBackfill() {
  return syncTimesheetFromDokoKin({ full: true });
}

async function _waitForTimesheetFetchRun(timeoutMs = 3 * 60 * 1000) {
  const start = Date.now();
  const TIMEOUT_MS = timeoutMs;
  await new Promise(r => setTimeout(r, 4000));
  while (Date.now() - start < TIMEOUT_MS) {
    try {
      const data = await apiFetch(
        `/repos/${OWNER}/${REPO}/actions/workflows/${TS_FETCH_WF}/runs?per_page=1&event=workflow_dispatch`);
      const run = data && data.workflow_runs && data.workflow_runs[0];
      if (run && run.status === 'completed') return run;
    } catch { /* ignore transient */ }
    await new Promise(r => setTimeout(r, 5000));
  }
  throw new Error('Timed out waiting for Timesheet Fetch run');
}

// ─── Sync payslip (dispatch workflow) ───────────────
// Re-fetches the payslip for a specific work-month from FJP (POST
// /api/payroll/salary/{year}/{month}) and updates payslip-history.json.
// `workYearMonth` is "YYYY-MM" of the WORK month (e.g. "2026-04"). The
// workflow's input `year_month` is the PAY month — i.e. work+1.
async function syncPayslipFromFJP(workYearMonth, opts = {}) {
  if (!sessionToken) {
    toast('🔒 Unlock first', 'error');
    return;
  }
  // workYearMonth optional — defaults to currently-viewed month.
  let wym = workYearMonth;
  if (!wym && _tsState.viewYear != null) {
    wym = `${_tsState.viewYear}-${String(_tsState.viewMonth + 1).padStart(2, '0')}`;
  }
  if (!wym) {
    toast('❌ No month selected', 'error');
    return;
  }
  // Convert work-month → pay-month (work + 1 month).
  let payYM = wym;
  if (window.OT_SALARY && typeof window.OT_SALARY.workMonthToPayMonth === 'function') {
    payYM = window.OT_SALARY.workMonthToPayMonth(wym);
  }
  const force = opts.force !== false;  // default true (user explicitly asked to re-fetch)
  const full = !!opts.full;
  const monthsBack = full ? '12' : '0';
  const btn = opts.btn || document.getElementById(full ? 'tsSyncPayslipFullBtn' : 'tsSyncPayslipBtn');
  const orig = btn ? btn.innerHTML : '';
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `${ICON('refresh', 14, 'animate-spin')} ${full ? 'Backfilling…' : 'Fetching…'}`;
  }
  try {
    const res = await fetch(
      `${API}/repos/${OWNER}/${REPO}/actions/workflows/${PAYSLIP_FETCH_WF}/dispatches`, {
      method: 'POST',
      headers: {
        'Authorization': `Bearer ${sessionToken}`,
        'Accept': 'application/vnd.github+json',
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ ref: 'main', inputs: {
        year_month: payYM,
        months_back: monthsBack,
        force: force ? 'true' : 'false',
      }}),
    });
    if (res.status !== 204) {
      const body = await res.text().catch(() => '');
      throw new Error(`HTTP ${res.status}${body ? ': ' + body.slice(0, 80) : ''}`);
    }
    toast(full
      ? `☁️ Backfilling payslips (12mo back from ${payYM}) — this can take a few minutes…`
      : `☁️ Pulling payslip ${payYM} (work ${wym}) — waiting…`);
    await _waitForPayslipFetchRun(full ? 6 * 60 * 1000 : 3 * 60 * 1000);
    await loadTimesheetData({ refresh: true });
    toast(full ? '✅ Payslips backfilled (12mo)' : `✅ Payslip ${payYM} synced`, 'success');
  } catch (e) {
    toast(`❌ Payslip sync failed: ${e.message}`, 'error');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = orig;
    }
  }
}

// Convenience: full 12-month payslip backfill (separate button). Anchors at
// the currently-viewed work month (or current month) and goes 12 months back.
async function syncPayslipFullBackfill(workYearMonth) {
  return syncPayslipFromFJP(workYearMonth, { full: true });
}

async function _waitForPayslipFetchRun(timeoutMs = 3 * 60 * 1000) {
  const start = Date.now();
  const TIMEOUT_MS = timeoutMs;
  await new Promise(r => setTimeout(r, 4000));
  while (Date.now() - start < TIMEOUT_MS) {
    try {
      const data = await apiFetch(
        `/repos/${OWNER}/${REPO}/actions/workflows/${PAYSLIP_FETCH_WF}/runs?per_page=1&event=workflow_dispatch`);
      const run = data && data.workflow_runs && data.workflow_runs[0];
      if (run && run.status === 'completed') {
        if (run.conclusion !== 'success') {
          throw new Error(`Workflow ${run.conclusion || 'failed'} — see Actions tab`);
        }
        return run;
      }
    } catch (err) {
      if (err && /Workflow/.test(err.message)) throw err;
    }
    await new Promise(r => setTimeout(r, 5000));
  }
  throw new Error('Timed out waiting for Payslip Fetch run');
}

// ─── Timesheet Calculate / Save Draft (write actions) ───
// Dispatch `timesheet-action.yml` which calls DokoKin's FES
// /api/timesheet/{calculate,save} endpoints. Writes go through Actions
// (PAT can't call DokoKin directly). `calculate` recomputes server-side
// totals; `calc-save` recomputes THEN persists as Draft (status=1, 一時保存).
// Submit (申請) is intentionally NOT wired — user does that on DokoKin.

async function _dispatchTimesheetAction(action, opts = {}) {
  const year = _tsState.viewYear;
  const month = _tsState.viewMonth + 1;
  if (year == null) throw new Error('No month selected');
  const inputs = {
    action,
    year: String(year),
    month: String(month),
    account: _tsState.account || 'tanvc',
  };
  if (opts.force) inputs.force = 'true';
  const res = await fetch(
    `${API}/repos/${OWNER}/${REPO}/actions/workflows/${TS_ACTION_WF}/dispatches`, {
    method: 'POST',
    headers: {
      'Authorization': `Bearer ${sessionToken}`,
      'Accept': 'application/vnd.github+json',
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ ref: 'main', inputs }),
  });
  if (res.status !== 204) {
    const body = await res.text().catch(() => '');
    throw new Error(`HTTP ${res.status}${body ? ': ' + body.slice(0, 80) : ''}`);
  }
}

// Latest action-run id BEFORE we dispatch, so the waiter can ignore a stale
// previously-completed run while our fresh run is still queued.
async function _peekLatestActionRunId() {
  try {
    const data = await apiFetch(
      `/repos/${OWNER}/${REPO}/actions/workflows/${TS_ACTION_WF}/runs?per_page=1&event=workflow_dispatch`);
    const run = data && data.workflow_runs && data.workflow_runs[0];
    return run ? run.id : null;
  } catch { return null; }
}

// Cheap peek at the freshness of one month inside the Gist cache. Returns the
// month snapshot's `fetched_at` (or null). ETag-cached, so a 304 returns the
// previous value (no false positive).
async function _peekTimesheetFetchedAt(key) {
  const gist = await apiFetch(`/gists/${GIST_ID_TIMESHEET}`);
  const f = gist.files && gist.files[TS_FILE];
  if (!f) return null;
  let content = f.content || '';
  if (f.truncated && f.raw_url) {
    try { const r = await fetch(f.raw_url, { cache: 'no-store' }); if (r.ok) content = await r.text(); }
    catch { /* keep truncated content */ }
  }
  if (!content) return null;
  let raw; try { raw = JSON.parse(content); } catch { return null; }
  const m = raw && raw.months && raw.months[key];
  return (m && m.fetched_at) || null;
}

// Wait for the dispatched action to finish — but take a fast exit as soon as
// the fresh month appears in the Gist (the action writes it BEFORE the ~4-8s
// email-send + token-rotation tail), so the user sees results sooner. We still
// watch run completion to catch blocked/error runs that never write the Gist.
async function _waitForTimesheetActionResult(baselineFetchedAt, baselineRunId) {
  const start = Date.now();
  const TIMEOUT_MS = 4 * 60 * 1000;
  const key = _tsKey();
  await new Promise(r => setTimeout(r, 2000));
  while (Date.now() - start < TIMEOUT_MS) {
    // Fast-path: fresh month written to the Gist cache → success, done early.
    try {
      const fa = await _peekTimesheetFetchedAt(key);
      if (fa && fa !== baselineFetchedAt) return { source: 'gist' };
    } catch { /* ignore transient */ }
    // Failure-path: run finished (blocked/error → no Gist write, or dry-run).
    try {
      const data = await apiFetch(
        `/repos/${OWNER}/${REPO}/actions/workflows/${TS_ACTION_WF}/runs?per_page=1&event=workflow_dispatch`);
      const run = data && data.workflow_runs && data.workflow_runs[0];
      if (run && run.id !== baselineRunId && run.status === 'completed') {
        return { source: 'run', run };
      }
    } catch { /* ignore transient */ }
    await new Promise(r => setTimeout(r, 3000));
  }
  throw new Error('Timed out waiting for Timesheet Action run');
}

// action=calculate — recompute server totals, then re-pull to reflect them.
async function recalcTimesheet() {
  if (!sessionToken) { toast('🔒 Unlock first', 'error'); return; }
  const btn = document.getElementById('tsRecalcBtn');
  const orig = btn ? btn.innerHTML : '';
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `${ICON('refresh', 14, 'animate-spin')} Calculating…`;
  }
  try {
    const baseFa = (_tsState.months[_tsKey()] || {}).fetched_at || null;
    const baseRunId = await _peekLatestActionRunId();
    await _dispatchTimesheetAction('calculate');
    toast('🧮 Calculate dispatched — waiting…');
    const result = await _waitForTimesheetActionResult(baseFa, baseRunId);
    if (result.source === 'run' && result.run.conclusion !== 'success') {
      throw new Error('Calculate failed — see Actions / email');
    }
    _tsState.calculatedKey = _tsKey();
    _refreshSaveDraftState();
    toast('🧮 Recalculated — refreshing…', 'success');
    // The action already wrote the recalculated month into the Gist cache,
    // so just reload from Gist — no second timesheet-fetch workflow needed.
    await loadTimesheetData({ refresh: true });
  } catch (e) {
    toast(`❌ ${e.message}`, 'error');
  } finally {
    if (btn) { btn.disabled = false; btn.innerHTML = orig; }
  }
}

// action=calc-save — confirm modal showing viewed-month totals, then
// recompute + persist Draft on DokoKin.
function calcAndSaveTimesheetDraft() {
  if (!sessionToken) { toast('🔒 Unlock first', 'error'); return; }
  if (_tsState.viewYear == null) { toast('❌ No month selected', 'error'); return; }
  if (_tsState.calculatedKey !== _tsKey()) {
    toast('🧮 Bấm Calculate trước', 'warning');
    return;
  }
  const key = _tsKey();
  const snap = _tsState.months[key];
  const s = (snap && snap.summary) || {};
  const monthNames = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  const monthLabel = `${monthNames[_tsState.viewMonth]} ${_tsState.viewYear}`;
  const rows = [
    ['Working hours', s.displayTotalWorkingHours],
    ['Actual worked', s.displayTotalActualWorkingTime],
    ['OT request', s.displayOTRequestHours],
    ['OT weekday', s.displayOvertimeHours],
    ['OT Sat/Hol', s.displayHolidayOvertimeHours],
    ['OT Sun', s.displaySundayOvertimeHours],
  ];
  const tableRows = rows.map(([k, v]) =>
    `<tr><td style="padding:4px 12px 4px 0;color:var(--muted-foreground)">${k}</td>`
    + `<td style="padding:4px 0;font-family:var(--font-mono);text-align:right">${(v && String(v).trim()) || '—'}</td></tr>`
  ).join('');
  const bodyHTML =
    `<p style="margin:0 0 var(--sp-3);font-size:var(--fs-sm);color:var(--muted-foreground)">`
    + `Recompute &amp; save <strong style="color:var(--foreground)">${monthLabel}</strong> as `
    + `<strong style="color:var(--foreground)">Draft (一時保存)</strong> on DokoKin. `
    + `This will <strong style="color:var(--foreground)">not</strong> submit (申請) — review on DokoKin before submitting.</p>`
    + `<table style="width:100%;border-collapse:collapse;font-size:var(--fs-sm)">${tableRows}</table>`
    + `<p style="margin:var(--sp-3) 0 0;font-size:var(--fs-xs);color:var(--muted-foreground)">`
    + `Pre-save guards run server-side; if anomalies are found the save is blocked and you'll get an email.</p>`;
  UIKit.openSheet({
    title: `Calculate & Save Draft`,
    bodyHTML,
    actions: [
      { label: 'Cancel', variant: 'btn-outline sm' },
      { label: 'Calculate & Save', variant: 'primary', onClick: () => _runCalcSaveTimesheet() },
    ],
  });
}

async function _runCalcSaveTimesheet(opts = {}) {
  const btn = document.getElementById('tsSaveDraftBtn');
  const orig = btn ? btn.innerHTML : '';
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `${ICON('refresh', 14, 'animate-spin')} Saving…`;
  }
  try {
    const baseFa = (_tsState.months[_tsKey()] || {}).fetched_at || null;
    const baseRunId = await _peekLatestActionRunId();
    await _dispatchTimesheetAction('calc-save', opts);
    toast('💾 Calculate & Save dispatched — waiting…');
    const result = await _waitForTimesheetActionResult(baseFa, baseRunId);
    if (result.source === 'run' && result.run.conclusion !== 'success') {
      throw new Error('Not saved — blocked by guard or error. Check email / Actions.');
    }
    toast('✅ Draft saved on DokoKin — refreshing…', 'success');
    // Action already pushed the saved month into the Gist cache → reload direct.
    await loadTimesheetData({ refresh: true });
  } catch (e) {
    toast(`❌ ${e.message}`, 'error');
  } finally {
    if (btn) { btn.disabled = false; btn.innerHTML = orig; }
  }
}

// ─── Skeletons ──────────────────────────────────────
function _tsSummarySkeleton() {
  let chips = '';
  for (let i = 0; i < 8; i++) {
    chips += `<div class="skeleton" style="height:48px;border-radius:var(--radius-md)"></div>`;
  }
  return `<div class="ts-summary-grid">${chips}</div>`;
}

function _tsTableSkeleton(n) {
  let html = '';
  for (let i = 0; i < n; i++) {
    let tds = '';
    for (let j = 0; j < 12; j++) {
      tds += `<td class="px-2 py-2"><div class="skeleton" style="height:12px;width:80%"></div></td>`;
    }
    html += `<tr>${tds}</tr>`;
  }
  return html;
}

// Expose for HTML inline handlers
window.initTimesheetPage = initTimesheetPage;
window.loadTimesheetData = loadTimesheetData;
window.tsNavMonth = tsNavMonth;
window.tsGoToday = tsGoToday;
window.syncTimesheetFromDokoKin = syncTimesheetFromDokoKin;
window.syncTimesheetFullBackfill = syncTimesheetFullBackfill;
window.syncPayslipFromFJP = syncPayslipFromFJP;
window.syncPayslipFullBackfill = syncPayslipFullBackfill;
window.recalcTimesheet = recalcTimesheet;
window.calcAndSaveTimesheetDraft = calcAndSaveTimesheetDraft;

// ─── Working Time Change Modal ──────────────────────
// Populated by openWorkingTimeChangeModal() from the lost-OT sheet's day row
// + the OT request record. Shape:
let _wtcState = {
  date: null,                // YYYY-MM-DD
  originalIn: '',            // HH:mm punch-in (may be '')
  originalInAbs: 0,          // punch-in in absolute minutes (day 00:00 basis)
  originalEnd: '',           // HH:mm punch-out (may be '')
  originalEndNextDay: false, // punch-out belongs to the next calendar day
  originalOutAbs: 0,
  breakMin: 0,
  recognizedMin: 0,          // d.actualWorking in minutes
  otRequest: '',             // HH:mm string (the requested OT span)
  gapMin: 0,                 // minutes lost (from _calcLostForDay)
  gapYen: 0,
  analysis: null,            // _wtcAnalyzeDay() result, or null → fallback UI
};

// ─── Working Time Change: gap analysis & side-aware suggestion ─────────────
// The old flow suggested `original checkout + lostMin` — blindly adding ALL
// lost minutes to the CHECKOUT side. When the gap actually sits on the
// check-in side (2026-12-06: request 18:00→03:15+1d, punches 21:46→03:01+1d)
// that suggestion fabricated hours nobody worked (08:01) — and with the day
// flag computed from raw HH:MM, "08:01 same-day" landed BEFORE the shift even
// started. The new flow decomposes the gap against the OT request's start/end,
// pre-fills corrections on the side(s) that are short, and shows the user a
// request-vs-record comparison. See KNOWLEDGE.md §3.42.

const WTC_DAY_MIN = 24 * 60;

// Pure analysis. otReq = OT request record {start, end} (HH:MM; end<start ⇒
// crosses midnight — same rule as ot-planner.js). Punches: d.in/d.out; an out
// earlier than the in belongs to the next calendar day. All minutes absolute
// from the shift day's 00:00. Returns null when no usable request start/end.
function _wtcAnalyzeDay(d, otReq) {
  if (!d || !otReq || !otReq.start || !otReq.end) return null;
  const reqStart = _hhmmToMin(otReq.start);
  const reqCross = otReq.end < otReq.start;
  const reqEnd = _hhmmToMin(otReq.end) + (reqCross ? WTC_DAY_MIN : 0);

  const hasIn = !!d.in, hasOut = !!d.out;
  if (!hasIn && !hasOut) return null;
  const inMin = hasIn ? _hhmmToMin(d.in) : null;
  const outCross = hasIn && hasOut && _hhmmToMin(d.out) < inMin;
  const outMin = hasOut ? _hhmmToMin(d.out) + (outCross ? WTC_DAY_MIN : 0) : null;

  // inGap: checked in LATER than requested start (missing head of the shift)
  // outGap: checked out EARLIER than requested end (missing tail)
  const inGap = inMin != null ? Math.max(0, inMin - reqStart) : 0;
  const outGap = outMin != null ? Math.max(0, reqEnd - outMin) : 0;

  const inBad = inGap > LOST_OT_TOLERANCE_MIN;
  const outBad = outGap > LOST_OT_TOLERANCE_MIN;
  const side = inBad && outBad ? 'both' : inBad ? 'in' : outBad ? 'out' : 'none';

  return {
    reqStart, reqEnd, reqCross, inMin, outMin, outCross, inGap, outGap, side,
    // Suggested fix = align punches with the OT request (user can still edit)
    sugIn: _minToHhmm(((reqStart % WTC_DAY_MIN) + WTC_DAY_MIN) % WTC_DAY_MIN),
    sugOut: _minToHhmm(((reqEnd % WTC_DAY_MIN) + WTC_DAY_MIN) % WTC_DAY_MIN),
    sugOutNextDay: reqCross,
  };
}

// Legacy fallback when no OT request record exists for the date: extend the
// checkout by lostMin — but with CORRECT day math (the old code computed
// nextDay from raw HH:MM, so a +1d punch of 03:01 + 5:00 became "08:01
// same-day", i.e. before the shift started).
function _wtcFallbackSuggestion(d, parts) {
  const inMin = _hhmmToMin(d && d.in);
  const outCross = !!(d && d.in && d.out && _hhmmToMin(d.out) < inMin);
  const outAbs = _hhmmToMin(d && d.out) + (outCross ? WTC_DAY_MIN : 0);
  const sugAbs = outAbs + ((parts && parts.lostMin) || 0);
  return {
    time: _minToHhmm(((sugAbs % WTC_DAY_MIN) + WTC_DAY_MIN) % WTC_DAY_MIN),
    nextDay: sugAbs >= WTC_DAY_MIN,
  };
}

// Best-effort OT request lookup from ot-requests.json — handles both a bare
// array and the {requests:[...]} wrapper. Null on any failure (modal then
// falls back to the low-confidence suggestion).
async function _findOtRequestForDate(date) {
  try {
    if (typeof _loadOtRequestsForConflicts !== 'function') return null;
    const raw = await _loadOtRequestsForConflicts();
    const arr = Array.isArray(raw) ? raw
      : (raw && Array.isArray(raw.requests)) ? raw.requests : [];
    return arr.find(r => r && r.date === date) || null;
  } catch { return null; }
}

// Live impact math from the times the user actually typed. (The old preview
// printed the static gapMin no matter what was entered.)
function _wtcPreviewCalc(s, newInHhmm, newOutHhmm, newOutNextDay) {
  const hasIn = !!(newInHhmm && /^\d{1,2}:\d{2}$/.test(newInHhmm));
  const inAbs = hasIn ? _hhmmToMin(newInHhmm) : s.originalInAbs;
  const outAbs = _hhmmToMin(newOutHhmm) + (newOutNextDay ? WTC_DAY_MIN : 0);
  const newRecognizedMin = Math.max(0, (outAbs - inAbs) - s.breakMin);
  const recoveredMin = newRecognizedMin - s.recognizedMin;
  let estYen = 0;
  if (recoveredMin > 0 && s.gapMin > 0) {
    estYen = Math.min(s.gapYen, Math.floor(s.gapYen * recoveredMin / s.gapMin));
  }
  return {
    newInHhmm: hasIn ? newInHhmm : (s.originalIn || '—'),
    startChanged: hasIn && newInHhmm !== s.originalIn,
    newOutHhmm, newOutNextDay,
    newRecognizedMin, recoveredMin, estYen,
  };
}

// Comparison table + guidance banner rendered into #wtcCompare.
function _wtcCompareHtml(s) {
  const a = s.analysis;
  const cell = 'padding:3px 6px;font-size:0.78rem;';
  const grid = 'display:grid;grid-template-columns:1.1fr 1fr 1fr 1.15fr;gap:2px;';
  const head = `<div style="${grid}font-weight:600;color:var(--muted-foreground);border-bottom:1px solid var(--border);margin-bottom:2px">
      <span style="${cell}"></span><span style="${cell}">OT Request</span><span style="${cell}">Ghi nhận</span><span style="${cell}">Chênh lệch</span>
    </div>`;
  const row = (label, c1, c2, c3, cls) =>
    `<div style="${grid}">
      <span style="${cell}color:var(--muted-foreground)">${label}</span>
      <span style="${cell}">${c1}</span><span style="${cell}">${c2}</span>
      <span style="${cell}${cls === 'bad' ? 'color:var(--destructive,#ef4444);font-weight:600' : cls === 'ok' ? 'color:var(--success,#22c55e)' : ''}">${c3}</span>
    </div>`;
  const hh = (m) => _minToHhmm(((m % WTC_DAY_MIN) + WTC_DAY_MIN) % WTC_DAY_MIN);

  if (!a) {
    return head
      + row('Check-in', '—', s.originalIn || '—', '', '')
      + row('Check-out', '—', (s.originalEnd || '—') + (s.originalEndNextDay ? ' (+1d)' : ''), '', '')
      + `<div style="margin-top:6px;font-size:0.78rem;color:var(--orange,#f59e0b)">⚠ Không tìm thấy OT request (giờ bắt đầu/kết thúc) cho ngày này — không so sánh được từng phía; gợi ý check-out bên dưới chỉ là suy diễn từ tổng giờ thiếu (kém chính xác).</div>`;
  }

  const inBad = a.inGap > LOST_OT_TOLERANCE_MIN;
  const outBad = a.outGap > LOST_OT_TOLERANCE_MIN;
  let html = head
    + row('Check-in (出勤)', hh(a.reqStart), s.originalIn || '—',
        inBad ? `muộn ${_minToHhmm(a.inGap)}` : '✓', inBad ? 'bad' : 'ok')
    + row('Check-out (退勤)', hh(a.reqEnd) + (a.reqCross ? ' (+1d)' : ''),
        (s.originalEnd || '—') + (a.outCross ? ' (+1d)' : ''),
        outBad ? `sớm ${_minToHhmm(a.outGap)}` : '✓', outBad ? 'bad' : 'ok')
    + row('Giờ công nhận', s.otRequest || '—', _minToHhmm(s.recognizedMin),
        s.gapMin > 0 ? `thiếu ${_minToHhmm(s.gapMin)}` : 'đủ', s.gapMin > 0 ? 'bad' : 'ok');

  let banner;
  if (a.side === 'in') {
    banner = `💡 Chênh lệch chính ở <strong>giờ check-in</strong> (muộn ${_minToHhmm(a.inGap)}). Đã điền sẵn check-in mới = <strong>${a.sugIn}</strong> theo OT request${outBad ? `; check-out nên là <strong>${a.sugOut}${a.sugOutNextDay ? ' (+1d)' : ''}</strong>` : ''}.`;
  } else if (a.side === 'out') {
    banner = `💡 Chênh lệch chính ở <strong>giờ check-out</strong> (sớm ${_minToHhmm(a.outGap)}). Đã điền sẵn check-out mới = <strong>${a.sugOut}${a.sugOutNextDay ? ' (+1d)' : ''}</strong> theo OT request.`;
  } else if (a.side === 'both') {
    banner = `💡 Cả hai phía đều thiếu so với OT request (vào muộn ${_minToHhmm(a.inGap)}, ra sớm ${_minToHhmm(a.outGap)}). Đã điền sẵn <strong>${a.sugIn}</strong> → <strong>${a.sugOut}${a.sugOutNextDay ? ' (+1d)' : ''}</strong> theo yêu cầu.`;
  } else {
    banner = `✓ Giờ vào/ra đã cover OT request — phần thiếu (${_minToHhmm(s.gapMin)}) chủ yếu do break không được tính công, không phải do giờ punch. Vẫn có thể sửa tay nếu cần.`;
  }
  return html + `<div style="margin-top:8px;padding:8px;background:var(--muted);border-radius:var(--radius-md);font-size:0.78rem;color:var(--muted-foreground)">${banner}</div>`;
}

function openWorkingTimeChangeModal(dayData) {
  // dayData = { date, day (detail row), otRequest, otReq, analysis,
  //             gapMin, gapYen, suggestedNewEnd, suggestedNewEndNextDay, suggestedNewStart }
  const d = dayData.day || {};
  const inMin0 = _hhmmToMin(d.in);
  const outCross0 = !!(d.in && d.out && _hhmmToMin(d.out) < inMin0);
  _wtcState = {
    date: dayData.date,
    originalIn: d.in || '',
    originalInAbs: inMin0,
    originalEnd: d.out || '',
    originalEndNextDay: outCross0,
    originalOutAbs: _hhmmToMin(d.out) + (outCross0 ? WTC_DAY_MIN : 0),
    breakMin: _hhmmToMin(d.break),
    recognizedMin: _hhmmToMin(d.actualWorking),
    otRequest: dayData.otRequest || '',
    gapMin: dayData.gapMin || 0,
    gapYen: dayData.gapYen || 0,
    analysis: dayData.analysis || null,
  };

  const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
  setVal('wtcDate', dayData.date);
  setVal('wtcNewEndTime', dayData.suggestedNewEnd || '');
  setVal('wtcNewEndDate', dayData.suggestedNewEndNextDay ? 'next' : 'same');

  // Check-in correction field — only meaningful when we have the OT request
  // start/end to compare against (analysis available).
  const inGroup = document.getElementById('wtcStartGroup');
  if (inGroup) inGroup.style.display = dayData.analysis ? '' : 'none';
  setVal('wtcNewStartTime', (dayData.analysis && dayData.suggestedNewStart) || '');

  // Side-aware default reason (user can still edit).
  const a = dayData.analysis;
  let reasonText = 'OT chưa được ghi nhận đủ — checkout quá sớm so với OT request';
  if (a && a.side === 'in') reasonText = 'Check-in muộn hơn OT request — sửa giờ vào theo yêu cầu';
  else if (a && a.side === 'out') reasonText = 'Checkout sớm hơn OT request — sửa giờ ra theo yêu cầu';
  else if (a && a.side === 'both') reasonText = 'Giờ vào/ra không cover OT request — sửa cả hai theo yêu cầu';
  else if (a && a.side === 'none') reasonText = 'Điều chỉnh giờ làm (OT request đã được cover — sửa theo thực tế)';
  setVal('wtcReason', reasonText);

  const cmp = document.getElementById('wtcCompare');
  if (cmp) cmp.innerHTML = _wtcCompareHtml(_wtcState);

  const statusEl = document.getElementById('wtcStatus');
  if (statusEl) statusEl.innerHTML = '';
  updateWtcPreview();

  document.getElementById('wtcModal').classList.add('open');
}

function closeWtcModal() {
  const modal = document.getElementById('wtcModal');
  if (modal) modal.classList.remove('open');
}

function updateWtcPreview() {
  const newTime = document.getElementById('wtcNewEndTime').value;
  const newDate = document.getElementById('wtcNewEndDate').value;
  const inEl = document.getElementById('wtcNewStartTime');
  const newIn = (inEl && inEl.offsetParent !== null) ? inEl.value : '';
  const preview = document.getElementById('wtcPreviewText');

  if (!newTime) {
    preview.textContent = '(Enter new checkout time to see impact)';
    return;
  }

  // Recompute from the entered times — NOT a static gap (old bug: the preview
  // showed the same "Hours recovered" no matter what the user typed).
  const calc = _wtcPreviewCalc(_wtcState, newIn, newTime, newDate === 'next');
  preview.textContent = formatWorkingTimeChangePreview(_wtcState, calc);
}

async function submitWorkingTimeChange() {
  const newTime = document.getElementById('wtcNewEndTime').value;
  const newDate = document.getElementById('wtcNewEndDate').value;
  const inEl = document.getElementById('wtcNewStartTime');
  const rawStart = (inEl && inEl.offsetParent !== null) ? inEl.value : '';
  // Only send the start correction when it actually differs from the record.
  const startVal = (rawStart && rawStart !== _wtcState.originalIn) ? rawStart : '';
  const reason = document.getElementById('wtcReason').value;
  const statusEl = document.getElementById('wtcStatus');
  const submitBtn = document.getElementById('wtcSubmitBtn');

  const { errors, warnings } = validateWorkingTimeChange(
    _wtcState.date, startVal, newTime, newDate === 'next', _wtcState);
  if (errors.length) {
    statusEl.innerHTML = errors.map(e => `❌ ${e}`).join('<br>');
    return;
  }
  if (warnings.length && !confirm(warnings.join('\n') + '\n\nTiếp tục gửi?')) {
    return;
  }

  submitBtn.disabled = true;
  statusEl.innerHTML = '⏳ Submitting...';

  try {
    // Dispatch workflow. apiFetch throws on non-2xx and returns parsed JSON
    // (null for a 204 dispatch response) on success — so reaching this line
    // without an exception already means the dispatch was accepted.
    const inputs = {
      action_type: 'working_time_change',
      date: _wtcState.date,
      new_end_time: newTime,
      new_end_next_day: String(newDate === 'next'),
      reason: reason,
    };
    if (startVal) inputs.new_start_time = startVal;
    await apiFetch(
      `/repos/${OWNER}/${REPO}/actions/workflows/${TS_ACTION_WF}/dispatches`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ref: 'main', inputs }),
      }
    );

    statusEl.innerHTML = '✅ Request submitted! Refresh in 30s to see updated timesheet.';
    setTimeout(() => {
      closeWtcModal();
      loadTimesheetData({ refresh: true });
    }, 2000);
  } catch (e) {
    statusEl.innerHTML = `❌ Error: ${e.message}`;
  } finally {
    submitBtn.disabled = false;
  }
}

// Hook input changes to update preview in real-time
document.addEventListener('DOMContentLoaded', function() {
  const timeInput = document.getElementById('wtcNewEndTime');
  const dateSelect = document.getElementById('wtcNewEndDate');
  const startTimeInput = document.getElementById('wtcNewStartTime');
  // 'input' fires on every keystroke/spinner tick — live preview while typing.
  if (timeInput) timeInput.addEventListener('input', updateWtcPreview);
  if (startTimeInput) startTimeInput.addEventListener('input', updateWtcPreview);
  if (dateSelect) dateSelect.addEventListener('change', updateWtcPreview);
});

// Validate new times before submit. Returns { errors, warnings } —
// errors block submit, warnings require confirm().
function validateWorkingTimeChange(date, newStartTime, newEndTime, isNextDay, base) {
  const errors = [];
  const warnings = [];
  const TIME_RE = /^\d{1,2}:\d{2}$/;

  if (!newEndTime || !TIME_RE.test(newEndTime)) {
    errors.push('Invalid time format (use HH:mm)');
    return { errors, warnings };  // no point checking date math on a malformed time
  }
  // Regex alone accepts "25:00" — enforce a real clock range.
  if (parseInt(newEndTime, 10) > 23) errors.push('Invalid hour in checkout time (use HH:mm)');
  if (newStartTime && !TIME_RE.test(newStartTime)) {
    errors.push('Invalid check-in time format (use HH:mm)');
  } else if (newStartTime && parseInt(newStartTime, 10) > 23) {
    errors.push('Invalid hour in check-in time (use HH:mm)');
  }

  // Sanity: corrected checkout must land AFTER corrected check-in. This catches
  // the old "08:01 same-day" class of nonsense (a +1d punch extended as if it
  // were same-day lands before the shift even started).
  if (!errors.length && base) {
    const inAbs = newStartTime ? _hhmmToMin(newStartTime) : base.originalInAbs;
    const outAbs = _hhmmToMin(newEndTime) + (isNextDay ? WTC_DAY_MIN : 0);
    if (outAbs <= inAbs) {
      errors.push('New checkout must be after check-in — chọn "Next day (翌日)" nếu ca làm qua mezzo đen');
    }
  }

  // Date window: DokoKin's exact backdating limit is unverified; the payroll
  // cutoff (~15th) is the real deadline. Hard-block only absurd ranges and
  // warn otherwise. The old rule (same day / yesterday / +3d future only)
  // blocked legitimate fixes for lost-OT days up to a payroll month old —
  // defeating the feature's purpose (e.g. 2026-12-06 caught on 12-13).
  // See KNOWLEDGE.md §3.42.
  const today = (typeof jstNow === 'function') ? jstNow() : new Date();
  const changeDate = new Date(date + 'T00:00:00+09:00');
  const daysDiff = Math.floor((today - changeDate) / (1000 * 60 * 60 * 24));

  if (daysDiff > 62) {
    errors.push('Date is more than ~2 months old — outside any payroll cycle');
  } else if (daysDiff < -7) {
    errors.push('Date is too far in the future');
  } else if (daysDiff > 7) {
    warnings.push(`Backdated ${daysDiff} days — DokoKin may reject if the payroll period is closed`);
  }

  // Payroll cutoff check (typically 15th) — not verified against the actual
  // DokoKin/FJP payroll calendar; shown as a warning only, never blocks submit.
  const payrollDay = 15;
  if (changeDate.getDate() > payrollDay) {
    warnings.push(`Payroll cutoff is ~${payrollDay}th — changes after that may not affect this month's salary`);
  }

  return { errors, warnings };
}

// Format preview text for display to user. `calc` comes from _wtcPreviewCalc —
// it reflects the times the user actually entered (the old version printed the
// static gap no matter what was typed).
function formatWorkingTimeChangePreview(s, calc) {
  const endSfx = s.originalEndNextDay ? ' (+1d)' : '';
  const newEndSfx = calc.newOutNextDay ? ' (+1d)' : '';
  const rec = calc.recoveredMin >= 0
    ? `+${_minToHhmm(calc.recoveredMin)}`
    : `−${_minToHhmm(Math.abs(calc.recoveredMin))}`;
  let text = `
Date: ${s.date}
Check-in : ${s.originalIn || '—'}  →  ${calc.newInHhmm}${calc.startChanged ? '' : '  (unchanged)'}
Check-out: ${s.originalEnd || '—'}${endSfx}  →  ${calc.newOutHhmm}${newEndSfx}

Giờ công nhận: ${_minToHhmm(s.recognizedMin)}  →  ${_minToHhmm(calc.newRecognizedMin)}
Phục hồi: ${rec}   (OT request: ${s.otRequest || '—'})
Gross ước tính: ¥${calc.estYen.toLocaleString()}`;
  if (s.breakMin > 0) {
    text += `\nBreak ${_minToHhmm(s.breakMin)} vẫn bị trừ — giờ công nhận = span − break.`;
  }
  text += `
Note: Actual amount depends on payroll rules & deductions.
Submit before payroll cutoff (usually 15th).`;
  return text.trim();
}

// Expose modal functions for HTML
window.openWorkingTimeChangeModal = openWorkingTimeChangeModal;
window.closeWtcModal = closeWtcModal;
window.submitWorkingTimeChange = submitWorkingTimeChange;
window.validateWorkingTimeChange = validateWorkingTimeChange;
window.formatWorkingTimeChangePreview = formatWorkingTimeChangePreview;

