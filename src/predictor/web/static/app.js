(() => {
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));

  let state = { leagues: [], selectedLeague: "ES1", sportFilter: "" };

  function toast(msg, isError = false) {
    const el = $("#toast");
    el.textContent = msg;
    el.style.borderColor = isError ? "#ef4444" : "#38bdf8";
    el.classList.remove("hidden");
    setTimeout(() => el.classList.add("hidden"), 4000);
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    if (res.status === 401) {
      showLogin();
      throw new Error("Unauthorized");
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    return data;
  }

  function showLogin() {
    $("#login-view").classList.remove("hidden");
    $("#app-view").classList.add("hidden");
  }

  function showApp() {
    $("#login-view").classList.add("hidden");
    $("#app-view").classList.remove("hidden");
  }

  function fmt(v, digits = 3) {
    return v === null || v === undefined ? "—" : Number(v).toFixed(digits);
  }

  function renderLeagueSelect() {
    const sel = $("#league-selector");
    const filtered = state.leagues.filter(
      (l) => !state.sportFilter || l.sport_family === state.sportFilter
    );
    sel.innerHTML = filtered
      .map(
        (l) =>
          `<option value="${l.league_code}">${l.league_code} — ${l.name} ${l.enabled ? "●" : "○"}</option>`
      )
      .join("");
    if (filtered.length && !filtered.some((l) => l.league_code === state.selectedLeague)) {
      state.selectedLeague = filtered[0].league_code;
    }
    sel.value = state.selectedLeague;
    $("#action-league-label").textContent = state.selectedLeague || "—";
  }

  function renderLeaguesTable() {
    const tbody = $("#leagues-table tbody");
    tbody.innerHTML = state.leagues
      .map(
        (l) => `
      <tr>
        <td class="mono">${l.league_code}</td>
        <td>${l.name}</td>
        <td>${l.sport_family}</td>
        <td class="mono">${l.refit_mode}</td>
        <td>${l.enabled ? '<span class="badge ok">ENABLED</span>' : '<span class="badge muted">OFF</span>'}</td>
        <td><button class="btn small toggle-btn" data-code="${l.league_code}" data-next="${!l.enabled}">${
          l.enabled ? "Disable" : "Enable"
        }</button></td>
      </tr>`
      )
      .join("");
    $$(".toggle-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api(`/api/actions/leagues/${btn.dataset.code}/toggle`, {
            method: "POST",
            body: JSON.stringify({ enabled: btn.dataset.next === "true", reason: "UI toggle" }),
          });
          toast(`${btn.dataset.code} updated forward-only`);
          await loadOverview();
        } catch (err) {
          toast(err.message, true);
        }
      });
    });
  }

  async function loadOverview() {
    const data = await api("/api/overview");
    showApp();
    $("#config-hash-pill").textContent = `cfg: ${data.config_hash}`;
    const rem = data.quota.credits_remaining;
    $("#quota-pill").textContent =
      rem === null || rem === undefined
        ? `Odds budget: ${data.quota.budget}`
        : `Odds credits: ${rem}/${data.quota.budget}`;
    $("#stat-matches").textContent = data.counts.matches;
    $("#stat-live").textContent = data.counts.live_forecasts;
    $("#stat-bt").textContent = data.counts.backtest_forecasts;
    $("#stat-scored").textContent = data.counts.scored_live;
    state.leagues = data.leagues;
    renderLeagueSelect();
    renderLeaguesTable();
  }

  async function loadForecasts() {
    const src = $("#forecast-source").value;
    const mkt = $("#market-filter").value;
    const params = new URLSearchParams({ source_table: src, limit: "150" });
    if (state.selectedLeague) params.set("league_code", state.selectedLeague);
    if (mkt) params.set("market", mkt);
    const rows = await api(`/api/forecasts?${params}`);
    const tbody = $("#forecasts-table tbody");
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="muted">No forecasts logged yet for this selection.</td></tr>';
      return;
    }
    tbody.innerHTML = rows
      .map((r) => {
        const line = r.line_value !== null && r.line_value !== undefined ? ` (${r.line_value})` : "";
        const statusClass =
          r.price_status === "captured"
            ? "ok"
            : r.price_status === "stale_snapshot"
            ? "warn"
            : "muted";
        const d = r.drivers_json || {};
        const driverText =
          d.lambda_home !== undefined
            ? `λH ${d.lambda_home} / λA ${d.lambda_away} / ρ ${d.rho}`
            : d.expected_margin !== undefined
            ? `margin ${d.expected_margin} / tot ${d.expected_total} / OT ${(d.ot_rate * 100).toFixed(1)}%`
            : "";
        return `
        <tr>
          <td class="mono">${String(r.kickoff_at).slice(0, 16).replace("T", " ")}</td>
          <td>${r.home_team_name} vs ${r.away_team_name}</td>
          <td class="mono">${r.market}</td>
          <td class="mono">${r.selection}${line}</td>
          <td class="mono">${(Number(r.probability) * 100).toFixed(1)}%</td>
          <td><span class="badge ${statusClass}">${r.price_status}</span>${
            r.odds_at_forecast ? ` <span class="mono">@${Number(r.odds_at_forecast).toFixed(2)}</span>` : ""
          }</td>
          <td class="mono muted">${driverText}</td>
        </tr>`;
      })
      .join("");
  }

  async function loadCalibration() {
    const src = $("#cal-source").value;
    const params = new URLSearchParams({ source_table: src });
    if (state.selectedLeague) params.set("league_code", state.selectedLeague);
    const data = await api(`/api/calibration?${params}`);
    $("#cal-summary").innerHTML = `
      <div class="stat-card"><span class="stat-label">Scored (n)</span><strong>${data.n_scored}</strong></div>
      <div class="stat-card"><span class="stat-label">Brier / Bench</span><strong>${fmt(data.mean_brier, 4)} / ${fmt(data.benchmark_brier, 4)}</strong></div>
      <div class="stat-card"><span class="stat-label">Log Loss / RPS</span><strong>${fmt(data.mean_log_loss, 4)} / ${fmt(data.mean_rps_1x2, 4)}</strong></div>
      <div class="stat-card"><span class="stat-label">CLV Ratio / Gate</span><strong>${fmt(data.mean_clv_odds_ratio, 4)} · ${
      data.edge_claim_eligible ? "ELIGIBLE" : `${data.n_scored}/${data.min_sample_for_edge_claim}`
    }</strong></div>
    `;
    const tbody = $("#cal-table tbody");
    tbody.innerHTML = data.bands
      .map(
        (b) => `
      <tr>
        <td class="mono">${b.bin}</td>
        <td class="mono">${b.n}</td>
        <td class="mono">${fmt(b.pred_mean, 4)}</td>
        <td class="mono">${fmt(b.hit_rate, 4)}</td>
        <td class="mono">${fmt(b.gap, 4)}</td>
        <td>${
          b.sufficient_sample
            ? '<span class="badge ok">n ≥ ' + data.min_calibration_band_n + "</span>"
            : '<span class="badge warn">low n</span>'
        }</td>
      </tr>`
      )
      .join("");
  }

  async function loadAudit() {
    const data = await api("/api/audit?limit=50");
    $("#audit-table tbody").innerHTML = data.audit_log
      .map(
        (a) => `
      <tr>
        <td class="mono">${String(a.changed_at).slice(0, 19).replace("T", " ")}</td>
        <td>${a.actor}</td>
        <td class="mono">${a.action}</td>
        <td class="mono">${a.league_code || "—"}</td>
        <td class="mono muted">${JSON.stringify(a.details_json).slice(0, 120)}</td>
      </tr>`
      )
      .join("") || '<tr><td colspan="5" class="muted">No audit entries yet.</td></tr>';

    $("#quota-table tbody").innerHTML = data.api_quota_log
      .map(
        (q) => `
      <tr>
        <td class="mono">${String(q.recorded_at).slice(0, 19).replace("T", " ")}</td>
        <td class="mono">${q.league_code || "—"}</td>
        <td class="mono">${q.estimated_credits}</td>
        <td class="mono">${q.credits_used ?? "—"}</td>
        <td class="mono">${q.credits_remaining ?? "—"}</td>
      </tr>`
      )
      .join("") || '<tr><td colspan="5" class="muted">No Odds API calls recorded yet.</td></tr>';
  }

  function setOutput(obj) {
    $("#action-output").textContent = typeof obj === "string" ? obj : JSON.stringify(obj, null, 2);
  }

  // Event wiring
  $("#login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("#login-error").classList.add("hidden");
    try {
      await api("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ token: $("#token-input").value }),
      });
      await loadOverview();
      await loadForecasts();
    } catch (err) {
      $("#login-error").textContent = err.message;
      $("#login-error").classList.remove("hidden");
    }
  });

  $("#logout-btn").addEventListener("click", async () => {
    await fetch("/api/auth/logout", { method: "POST" });
    showLogin();
  });

  $("#sport-filter").addEventListener("change", (e) => {
    state.sportFilter = e.target.value;
    renderLeagueSelect();
    loadForecasts().catch(() => {});
  });

  $("#league-selector").addEventListener("change", (e) => {
    state.selectedLeague = e.target.value;
    $("#action-league-label").textContent = state.selectedLeague;
    loadForecasts().catch(() => {});
    loadCalibration().catch(() => {});
  });

  $$(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      $$(".tab").forEach((t) => t.classList.remove("active"));
      $$(".tab-panel").forEach((p) => p.classList.remove("active"));
      tab.classList.add("active");
      $(`#tab-${tab.dataset.tab}`).classList.add("active");
      if (tab.dataset.tab === "matches") loadForecasts().catch(() => {});
      if (tab.dataset.tab === "calibration") loadCalibration().catch(() => {});
      if (tab.dataset.tab === "audit") loadAudit().catch(() => {});
    });
  });

  $("#refresh-forecasts").addEventListener("click", () => loadForecasts().catch((e) => toast(e.message, true)));
  $("#forecast-source").addEventListener("change", () => loadForecasts().catch(() => {}));
  $("#market-filter").addEventListener("change", () => loadForecasts().catch(() => {}));
  $("#refresh-cal").addEventListener("click", () => loadCalibration().catch((e) => toast(e.message, true)));
  $("#cal-source").addEventListener("change", () => loadCalibration().catch(() => {}));
  $("#refresh-audit").addEventListener("click", () => loadAudit().catch((e) => toast(e.message, true)));

  async function runWithBusy(btnSelector, busyMsg, fn) {
    const btn = $(btnSelector);
    if (btn) btn.disabled = true;
    setOutput(busyMsg);
    try {
      await fn();
    } catch (e) {
      setOutput(`ERROR: ${e.message}`);
      toast(e.message, true);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  $("#btn-preview-odds").addEventListener("click", () =>
    runWithBusy("#btn-preview-odds", "Checking credit cost...", async () => {
      setOutput(await api(`/api/odds/preview?league_code=${state.selectedLeague}`));
    })
  );
  $("#btn-fetch-odds").addEventListener("click", () =>
    runWithBusy("#btn-fetch-odds", "Fetching odds snapshot...", async () => {
      const res = await api("/api/actions/fetch-odds", { method: "POST", body: JSON.stringify({ league_code: state.selectedLeague }) });
      setOutput(res); toast("Odds snapshot captured"); await loadOverview();
    })
  );
  $("#btn-sync-fixtures").addEventListener("click", () =>
    runWithBusy("#btn-sync-fixtures", `Syncing live fixtures for ${state.selectedLeague}...`, async () => {
      const res = await api("/api/actions/sync-fixtures", { method: "POST", body: JSON.stringify({ league_code: state.selectedLeague }) });
      setOutput(res); toast("Fixtures synced"); await loadOverview();
    })
  );
  $("#btn-sync-history").addEventListener("click", () =>
    runWithBusy("#btn-sync-history", `Bulk-syncing 7 seasons for ${state.selectedLeague}...`, async () => {
      const res = await api("/api/actions/sync-history", { method: "POST", body: JSON.stringify({ league_code: state.selectedLeague, n_seasons: 7 }) });
      setOutput(res); toast(`History synced: ${res.matches_upserted} matches`); await loadOverview();
    })
  );
  $("#btn-run-pipeline").addEventListener("click", () =>
    runWithBusy("#btn-run-pipeline", `Running forecast & scoring for ${state.selectedLeague}...`, async () => {
      const res = await api("/api/actions/run-pipeline", { method: "POST", body: JSON.stringify({ league_code: state.selectedLeague }) });
      setOutput(res); toast("Forecast & scoring completed"); await loadOverview(); await loadForecasts();
    })
  );
  $("#btn-run-backtest").addEventListener("click", () =>
    runWithBusy("#btn-run-backtest", `Running walk-forward backtest for ${state.selectedLeague}...`, async () => {
      const res = await api("/api/actions/backtest", { method: "POST", body: JSON.stringify({ league_code: state.selectedLeague, run_kind: "backtest" }) });
      setOutput(res); toast("Backtest completed"); await loadOverview();
    })
  );

  $("#news-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      const res = await api("/api/actions/team-news", {
        method: "POST",
        body: JSON.stringify({
          match_id: fd.get("match_id"),
          team_id: fd.get("team_id"),
          event_type: fd.get("event_type"),
          effective_at: fd.get("effective_at"),
          attack_mult: Number(fd.get("attack_mult")),
          defense_mult: Number(fd.get("defense_mult")),
          pace_mult: Number(fd.get("pace_mult")),
          notes: fd.get("notes"),
        }),
      });
      setOutput(res); toast("Team news event appended"); e.target.reset();
    } catch (err) { toast(err.message, true); }
  });

  $("#csv-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      const res = await api("/api/actions/import-basketball-csv", {
        method: "POST",
        body: JSON.stringify({ league_code: fd.get("league_code"), csv_text: fd.get("csv_text") }),
      });
      setOutput(res); toast("Basketball CSV imported"); await loadOverview();
    } catch (err) { toast(err.message, true); }
  });

  // Auto-resume session if cookie already set
  loadOverview().then(loadForecasts).catch(() => showLogin());
})();
