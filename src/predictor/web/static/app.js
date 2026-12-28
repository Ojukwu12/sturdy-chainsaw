(() => {
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));

  let state = {
    leagues: [],
    selectedLeague: "ES1",
    sportFilter: "",
    recommendations: [],
    selectedMatchId: null,
    selectedModelView: "full-season",
    selectedSeason: "",
    holdoutReadiness: null,
  };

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
    if (!res.ok) {
      const detail = data.detail;
      const message = typeof detail === "string" ? detail : detail ? JSON.stringify(detail) : `HTTP ${res.status}`;
      throw new Error(message);
    }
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

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (character) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    })[character]);
  }

  function formatProbability(value) {
    if (value === null || value === undefined) return "—";
    const percent = Number(value) * 100;
    return percent < 1 ? "<1%" : `${percent.toFixed(1)}%`;
  }

  function displayMarket(market) {
    const quarter = /^quarter_([1-4])_(moneyline|totals)$/.exec(market);
    if (quarter) return `Q${quarter[1]} ${quarter[2] === "moneyline" ? "Winner" : "Total"}`;
    const labels = {
      "1x2": "Match Result",
      moneyline: "Winner",
      totals: "Full Game Total",
      double_chance: "Double Chance",
      btts: "Both Teams to Score",
      correct_score: "Correct Score",
      asian_handicap: "Asian Handicap",
      team_total_home: "Home Team Total",
      team_total_away: "Away Team Total",
      first_half_totals: "First-Half Goals",
      second_half_totals: "Second-Half Goals",
      corners_totals: "Match Corners",
      first_half_corners_totals: "First Half Corners",
    };
    return labels[market] || market.replaceAll("_", " ");
  }

  function displaySelection(row) {
    if (row.selection === "home") return row.home_team_name;
    if (row.selection === "away") return row.away_team_name;
    if (row.selection === "draw") return "Draw";
    const labels = {
      home_draw: "Home or Draw",
      home_away: "Home or Away",
      draw_away: "Draw or Away",
      yes: "Yes",
      no: "No",
      over: "Over",
      under: "Under",
    };
    if (labels[row.selection]) return labels[row.selection];
    return row.selection;
  }

  function renderLeagueSelect() {
    const sel = $("#league-selector");
    if ($("#sport-filter").value !== state.sportFilter) {
      $("#sport-filter").value = state.sportFilter;
    }
    const filtered = state.leagues.filter(
      (l) => l.enabled && (!state.sportFilter || l.sport_family === state.sportFilter)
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
    renderSportFilters();
  }

  function renderSportFilters() {
    const league = state.leagues.find((l) => l.league_code === state.selectedLeague);
    const sport = league ? league.sport_family : state.sportFilter;
    const marketSelect = $("#market-filter");
    const footballMarkets = [
      ["", "All Football Markets"],
      ["1x2", "1X2"],
      ["double_chance", "Double Chance"],
      ["btts", "Both Teams to Score"],
      ["totals", "Totals"],
      ["first_half_totals", "First Half Goals O/U"],
      ["second_half_totals", "Second Half Goals O/U"],
      ["corners_totals", "Match Corners O/U"],
      ["first_half_corners_totals", "First Half Corners O/U"],
      ["team_total_home", "Home Team Total"],
      ["team_total_away", "Away Team Total"],
      ["asian_handicap", "Asian Handicap"],
      ["correct_score", "Correct Score"],
      ["clean_sheet_home", "Home Clean Sheet"],
      ["clean_sheet_away", "Away Clean Sheet"],
    ];
    const basketballMarkets = [
      ["", "All Basketball Markets"],
      ["moneyline", "Moneyline"],
      ["spread", "Spread"],
      ["totals", "Totals"],
      ...[1, 2, 3, 4].flatMap((q) => [
        [`quarter_${q}_moneyline`, `Q${q} Winner`],
        [`quarter_${q}_totals`, `Q${q} Total O/U`],
      ]),
      ["team_total_home", "Home Team Total"],
      ["team_total_away", "Away Team Total"],
    ];
    const markets = sport === "football" ? footballMarkets : basketballMarkets;
    const current = marketSelect.value;
    marketSelect.innerHTML = markets
      .map(([value, label]) => `<option value="${value}">${label}</option>`)
      .join("");
    if (markets.some(([value]) => value === current)) marketSelect.value = current;
    $("#forecast-panel-title").textContent =
      sport === "football" ? "Football Forecasts" : sport === "basketball" ? "Basketball Forecasts" : "Upcoming & Recent Forecasts";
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

  async function loadMatchNavigation() {
    if (!state.selectedLeague) return;
    const leagueCode = encodeURIComponent(state.selectedLeague);
    const seasons = await api(`/api/leagues/${leagueCode}/seasons`);
    const seasonSelect = $("#match-season-selector");
    seasonSelect.innerHTML = seasons
      .map((season) => `<option value="${escapeHtml(season)}">${escapeHtml(season)}</option>`)
      .join("");
    if (seasons.length && !seasons.includes(state.selectedSeason)) {
      state.selectedSeason = seasons[0];
    }
    seasonSelect.value = state.selectedSeason;
    if (!state.selectedSeason) {
      $("#matchday-list").innerHTML = '<span class="muted small-text">No seasons available.</span>';
      $("#fixture-list").innerHTML = "";
      $("#fixture-list-title").textContent = "Fixtures";
      return;
    }
    const matches = await api(
      `/api/matches?league_code=${leagueCode}&season=${encodeURIComponent(state.selectedSeason)}&limit=2000`
    );
    const groups = new Map();
    matches.forEach((match) => {
      const matchday = match.matchday;
      const kickoffDate = String(match.kickoff_at || "").slice(0, 10);
      const key = matchday === null ? `date:${kickoffDate}` : `matchday:${matchday}`;
      const label = matchday === null ? kickoffDate || "Date unavailable" : `Matchday ${matchday}`;
      if (!groups.has(key)) groups.set(key, { key, label, matchday, matches: [] });
      groups.get(key).matches.push(match);
    });
    const orderedGroups = Array.from(groups.values()).sort((left, right) => {
      if (left.matchday !== null && right.matchday !== null) {
        return Number(left.matchday) - Number(right.matchday);
      }
      return left.label.localeCompare(right.label);
    });
    const list = $("#matchday-list");
    if (!orderedGroups.length) {
      list.innerHTML = '<span class="muted small-text">No fixtures found for this season.</span>';
      $("#fixture-list").innerHTML = "";
      $("#fixture-list-title").textContent = "Fixtures";
      return;
    }
    list.innerHTML = orderedGroups
      .map((group) => `<button class="matchday-button" data-group="${escapeHtml(group.key)}">${escapeHtml(group.label)}<span>${group.matches.length}</span></button>`)
      .join("");
    $$(".matchday-button").forEach((button) => {
      button.addEventListener("click", () => {
        $$(".matchday-button").forEach((item) => item.classList.remove("active"));
        button.classList.add("active");
        const group = orderedGroups.find((item) => item.key === button.dataset.group);
        const fixtures = group ? group.matches : [];
        $("#fixture-list-title").textContent = `${group ? group.label : "Fixtures"} · ${fixtures.length} games`;
        $("#fixture-list").innerHTML = fixtures
          .map((match) => `
            <button class="fixture-button" data-match-id="${escapeHtml(match.match_id)}">
              <span class="fixture-teams"><strong>${escapeHtml(match.home_team_name)}</strong><span>vs</span><strong>${escapeHtml(match.away_team_name)}</strong></span>
              <span class="fixture-meta"><span class="mono muted">${escapeHtml(String(match.kickoff_at).slice(0, 16).replace("T", " "))} UTC</span><span class="badge ${match.status === "finished" ? "muted" : "ok"}">${escapeHtml(match.status)}</span></span>
            </button>
          `)
          .join("");
        $$(".fixture-button").forEach((fixture) => {
          fixture.addEventListener("click", () => openMatchDetail(fixture.dataset.matchId));
        });
      });
    });
    list.querySelector(".matchday-button")?.click();
  }

  function renderOutcomeCell(row, match) {
    const label = displaySelection({
      ...row,
      home_team_name: match.home_team_name,
      away_team_name: match.away_team_name,
    });
    const price = row.market_odds === null ? "Odds missing" : `@${Number(row.market_odds).toFixed(2)}`;
    const gap = row.gap === null ? "" : ` · gap ${row.gap >= 0 ? "+" : ""}${(Number(row.gap) * 100).toFixed(1)}pp`;
    const marketPercent = row.market_probability === null
      ? ""
      : ` · market ${formatProbability(row.market_probability)}`;
    return `
      <div class="outcome-cell">
        <div class="outcome-cell-head"><strong>${escapeHtml(label)}</strong><span class="mono">${escapeHtml(price)}</span></div>
        <div class="outcome-probability">${formatProbability(row.model_probability)}</div>
        <div class="muted small-text">Model probability${escapeHtml(marketPercent)}${escapeHtml(gap)}</div>
        <div class="muted small-text">Fair ${row.fair_odds === null ? "—" : Number(row.fair_odds).toFixed(2)} · n=${Number(row.sample_size)}</div>
      </div>`;
  }

  function renderMarketBoard(gridData) {
    const board = $("#market-board");
    if (gridData.insufficient_data) {
      board.innerHTML = '<div class="card market-empty">Opponent-reaction view is insufficient-data only; no eligible forecasts are available.</div>';
      return;
    }
    if (!gridData.grid.length) {
      board.innerHTML = '<div class="card market-empty">No forecasts are available for this fixture and model view.</div>';
      return;
    }
    const marketGroups = new Map();
    gridData.grid.forEach((row) => {
      if (!marketGroups.has(row.market)) marketGroups.set(row.market, []);
      marketGroups.get(row.market).push(row);
    });
    const cards = Array.from(marketGroups.entries()).sort(([left], [right]) =>
      displayMarket(left).localeCompare(displayMarket(right))
    ).map(([market, rows]) => {
      const sampleSize = Math.max(...rows.map((row) => Number(row.sample_size) || 0));
      let body;
      if (rows.some((row) => row.selection === "over" || row.selection === "under")) {
        const lines = new Map();
        rows.forEach((row) => {
          const line = row.line === null ? "—" : String(row.line);
          if (!lines.has(line)) lines.set(line, {});
          lines.get(line)[row.selection] = row;
        });
        body = `<div class="total-market-table">
          <div class="total-market-heading"><span>Line</span><span>Over</span><span>Under</span></div>
          ${Array.from(lines.entries()).sort(([a], [b]) => Number(a) - Number(b)).map(([line, selections]) => `
            <div class="total-market-row">
              <strong class="total-line">${escapeHtml(line)}</strong>
              ${selections.over ? renderOutcomeCell(selections.over, gridData.match) : '<div class="outcome-cell muted">Not offered</div>'}
              ${selections.under ? renderOutcomeCell(selections.under, gridData.match) : '<div class="outcome-cell muted">Not offered</div>'}
            </div>
          `).join("")}
        </div>`;
      } else {
        body = `<div class="outcome-grid">${rows.map((row) => renderOutcomeCell(row, gridData.match)).join("")}</div>`;
      }
      return `<section class="card market-card">
        <div class="market-card-header"><h3>${escapeHtml(displayMarket(market))}</h3><span class="pill">training n=${sampleSize}</span></div>
        ${body}
      </section>`;
    });
    board.innerHTML = cards.join("");
  }

  async function openMatchDetail(matchId) {
    state.selectedMatchId = matchId;
    $("#match-navigation").classList.add("hidden");
    $("#match-detail").classList.remove("hidden");
    await loadMatchDetail();
  }

  async function loadMatchDetail() {
    if (!state.selectedMatchId) return;
    const modelView = state.selectedModelView;
    const [gridData, picks] = await Promise.all([
      api(`/api/matches/${state.selectedMatchId}/market-grid?model_view=${encodeURIComponent(modelView)}`),
      api(`/api/matches/${state.selectedMatchId}/picks?model_view=${encodeURIComponent(modelView)}`),
    ]);
    const match = gridData.match;
    $("#match-detail-title").textContent = `${match.home_team_name} vs ${match.away_team_name}`;
    $("#player-projection-panel").classList.toggle("hidden", match.sport_family !== "basketball");
    $("#match-detail-meta").textContent =
      `${match.league_name} · ${match.season} · Matchday ${match.matchday ?? "—"} · ${String(match.kickoff_at).slice(0, 16).replace("T", " ")} UTC`;

    const modelPick = picks.model_recommendation;
    const candidate = modelPick && modelPick.candidate;
    $("#model-recommendation").innerHTML = !candidate
      ? `<section class="card model-recommendation-card"><div class="market-card-header"><h3>Model Value Recommendation</h3><span class="badge muted">NO VALUE PICK</span></div><p class="muted small-text">No priced selection has both positive expected value and positive market gap for this view.</p></section>`
      : `<section class="card model-recommendation-card">
          <div class="market-card-header">
            <h3>${modelPick.status === "recommended" ? "Model Value Recommendation" : "Provisional Value Candidate"}</h3>
            <span class="badge ${modelPick.status === "recommended" ? "ok" : "warn"}">${modelPick.status === "recommended" ? "CALIBRATED" : "UNVALIDATED"}</span>
          </div>
          <strong>${escapeHtml(displaySelection({ ...candidate, home_team_name: match.home_team_name, away_team_name: match.away_team_name }))} · ${escapeHtml(displayMarket(candidate.market))}${candidate.line_value === null ? "" : ` ${escapeHtml(candidate.line_value)}`}</strong>
          <p class="small-text">Model ${formatProbability(candidate.probability)} · odds ${candidate.odds_at_forecast === null ? "—" : Number(candidate.odds_at_forecast).toFixed(2)} · expected return ${candidate.expected_return >= 0 ? "+" : ""}${(Number(candidate.expected_return) * 100).toFixed(1)}% · market gap +${(Number(candidate.gap) * 100).toFixed(1)}pp</p>
          <p class="muted small-text">Scored calibration observations: ${Number(candidate.calibration_samples)} / ${Number(modelPick.minimum_calibration_samples)} required. ${modelPick.status === "recommended" ? "Ranked by expected value, not raw probability." : "Shown for research only; no validated recommendation is available yet."}</p>
        </section>`;

    const slotLabels = [
      ["low_risk", "Low Risk"],
      ["high_risk_high_probability", "High Risk · High Probability"],
      ["high_risk_low_probability", "High Risk · Low Probability"],
    ];
    $("#match-pick-slots").innerHTML = slotLabels
      .map(([key, label]) => {
        const slot = picks[key];
        if (slot.status === "no pick" || !slot.selection) {
          return `<div class="pick-slot"><strong>${label}</strong><span class="muted">no pick</span></div>`;
        }
        return `
          <div class="pick-slot">
            <strong>${label}</strong>
            <div>${escapeHtml(displaySelection(slot))} · ${slot.odds_at_forecast ? `@${Number(slot.odds_at_forecast).toFixed(2)}` : "Odds pending"}</div>
            <div class="mono">${formatProbability(slot.probability)}</div>
            <div class="${Number(slot.gap) >= 0 ? "gap-positive" : "gap-negative"}">Gap ${(Number(slot.gap) * 100).toFixed(1)}%</div>
            <div class="muted small-text">${escapeHtml(slot.rule)}</div>
          </div>`;
      })
      .join("");

    renderMarketBoard(gridData);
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

  async function loadRecommendations() {
    const modelView = $("#recommendation-model-view").value;
    const params = new URLSearchParams({ limit: "1000", mode: "by_match", model_view: modelView });
    if (state.selectedLeague) params.set("league_code", state.selectedLeague);
    const rows = await api(`/api/recommendations?${params}`);
    state.recommendations = rows;
    const grid = $("#recommendations-grid");
    if (!rows.length) {
      grid.innerHTML =
        '<div class="recommendation-empty">No upcoming fixtures have forecasts for this model view. Sync fixtures and run forecasts.</div>';
      return;
    }
    const grouped = new Map();
    rows.forEach((row) => {
      const kickoffDate = String(row.kickoff_at || "").slice(0, 10);
      const key = row.matchday === null ? `date:${kickoffDate}` : `matchday:${row.matchday}`;
      const label = row.matchday === null ? kickoffDate || "Date unavailable" : `Matchday ${row.matchday}`;
      if (!grouped.has(key)) grouped.set(key, { label, rows: [] });
      grouped.get(key).rows.push(row);
    });
    grid.innerHTML = Array.from(grouped.entries()).sort(([, left], [, right]) => {
      if (left.rows[0].matchday !== null && right.rows[0].matchday !== null) {
        return Number(left.rows[0].matchday) - Number(right.rows[0].matchday);
      }
      return left.label.localeCompare(right.label);
    }).map(([, group]) => `
      <section class="recommendation-round">
        <h3>${escapeHtml(group.label)}</h3>
        <div class="recommendation-grid">
          ${group.rows.map((row) => {
            const recommendation = row.recommendation;
            const candidate = recommendation.candidate;
            const recommended = recommendation.status === "recommended";
            const provisional = recommendation.status === "insufficient_calibration";
            const kickoff = String(row.kickoff_at || "").slice(0, 16).replace("T", " ");
            const pick = candidate
              ? `<div class="recommendation-pick">
                   <strong>${escapeHtml(displaySelection({ ...candidate, home_team_name: row.home_team_name, away_team_name: row.away_team_name }))} · ${escapeHtml(displayMarket(candidate.market))}${candidate.line_value === null ? "" : ` ${escapeHtml(candidate.line_value)}`}</strong>
                   <span class="mono">${formatProbability(candidate.probability)}</span>
                 </div>
                 <p class="muted small-text">@${Number(candidate.odds_at_forecast).toFixed(2)} · expected return ${candidate.expected_return >= 0 ? "+" : ""}${(Number(candidate.expected_return) * 100).toFixed(1)}% · market gap +${(Number(candidate.gap) * 100).toFixed(1)}pp · calibration ${Number(candidate.calibration_samples)}/${Number(recommendation.minimum_calibration_samples)}</p>`
              : `<p class="muted small-text">${recommendation.status === "no_positive_value" ? "No priced selection has positive expected value and market gap." : "No eligible value candidate."}</p>`;
            return `<article class="recommendation-card">
              <div class="recommendation-card-head">
                <span class="pill">${escapeHtml(kickoff)} UTC</span>
                <span class="badge ${recommended ? "ok" : provisional ? "warn" : "muted"}">${recommended ? "VALUE RECOMMENDATION" : provisional ? "PROVISIONAL · LOW SAMPLE" : "NO VALUE PICK"}</span>
              </div>
              <h4>${escapeHtml(row.home_team_name)} vs ${escapeHtml(row.away_team_name)}</h4>
              ${pick}
              <button class="btn small open-recommended-match" data-match-id="${escapeHtml(row.match_id)}">Open game markets</button>
            </article>`;
          }).join("")}
        </div>
      </section>
    `).join("");
    $$(".open-recommended-match").forEach((button) => {
      button.addEventListener("click", async () => {
        document.querySelector('.tab[data-tab="matches"]').click();
        await openMatchDetail(button.dataset.matchId);
      });
    });
  }

  async function loadForecasts() {
    const src = $("#forecast-source").value;
    const mkt = $("#market-filter").value;
    const modelView = $("#model-view-filter").value;
    const params = new URLSearchParams({ source_table: src, limit: "1000", latest_only: src === "forecasts" ? "true" : "false" });
    if (state.selectedLeague) params.set("league_code", state.selectedLeague);
    if (mkt) params.set("market", mkt);
    if (modelView) params.set("model_view", modelView);
    const dateValue = $("#date-filter").value;
    if (dateValue) params.set("kickoff_date", dateValue);
    const rows = await api(`/api/forecasts?${params}`);
    const selection = $("#selection-filter").value;
    const minProbability = Number($("#probability-filter").value || 0);
    const oddsStatus = $("#odds-filter").value;
    const filtered = rows.filter((r) => {
      if (selection && String(r.selection).toLowerCase() !== selection.toLowerCase()) return false;
      if (Number(r.probability) < minProbability) return false;
      if (oddsStatus && r.price_status !== oddsStatus) return false;
      return true;
    });
    const selections = Array.from(new Set(rows.map((r) => r.selection).filter(Boolean))).sort();
    const selectionSelect = $("#selection-filter");
    const selectionValue = selectionSelect.value;
    selectionSelect.innerHTML =
      '<option value="">All Selections</option>' +
      selections.map((value) => `<option value="${value}">${value}</option>`).join("");
    if (selections.includes(selectionValue)) selectionSelect.value = selectionValue;
    const tbody = $("#forecasts-table tbody");
    if (modelView === "opponent-reaction" && !rows.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="muted">insufficient data</td></tr>';
      return;
    }
    if (!filtered.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="muted">No forecasts match the selected filters.</td></tr>';
      return;
    }
    tbody.innerHTML = filtered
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
        const sampleText = r.n_training_matches !== undefined && r.n_training_matches !== null
          ? `n=${r.n_training_matches}`
          : "";
        return `
        <tr>
          <td class="mono">${String(r.kickoff_at).slice(0, 16).replace("T", " ")}</td>
          <td>${r.home_team_name} vs ${r.away_team_name}</td>
          <td class="mono">${displayMarket(r.market)}</td>
          <td class="mono">${displaySelection(r)}${line}</td>
          <td class="mono">${(Number(r.probability) * 100).toFixed(1)}%</td>
          <td><span class="badge ${statusClass}">${r.price_status}</span>${
            r.odds_at_forecast ? ` <span class="mono">@${Number(r.odds_at_forecast).toFixed(2)}</span>` : ""
          }</td>
          <td class="mono muted">${[sampleText, driverText].filter(Boolean).join(" / ")}</td>
        </tr>`;
      })
      .join("");
  }

  async function loadCalibration() {
    const src = $("#cal-source").value;
    const params = new URLSearchParams({ source_table: src });
    if (state.selectedLeague) params.set("league_code", state.selectedLeague);
    const data = await api(`/api/calibration?${params}`);
    const clvCi = data.clv_odds_ratio_ci95;
    const asPercent = (value) =>
      value === null || value === undefined ? "—" : `${(Number(value) * 100).toFixed(1)}%`;
    $("#cal-summary").innerHTML = `
      <div class="stat-card"><span class="stat-label">Scored (n)</span><strong>${data.n_scored}</strong></div>
      <div class="stat-card"><span class="stat-label">Brier / Bench</span><strong>${fmt(data.mean_brier, 4)} / ${fmt(data.benchmark_brier, 4)}</strong></div>
      <div class="stat-card"><span class="stat-label">Log Loss / Bench / RPS</span><strong>${fmt(data.mean_log_loss, 4)} / ${fmt(data.benchmark_log_loss, 4)} / ${fmt(data.mean_rps_1x2, 4)}</strong></div>
      <div class="stat-card">
        <span class="stat-label">CLV Ratio (95% CI)</span>
        <strong>${fmt(data.mean_clv_odds_ratio, 4)} · ${clvCi ? `${fmt(clvCi.lower, 4)}–${fmt(clvCi.upper, 4)}` : "—"}</strong>
        <span class="muted small-text">${data.n_matches_with_clv}/${data.min_sample_for_edge_claim} matches · ${
          data.edge_claim_eligible ? "ELIGIBLE" : data.edge_claim_reasons.join(", ")
        }</span>
      </div>
    `;
    const tbody = $("#cal-table tbody");
    tbody.innerHTML = data.bands
      .map(
        (b) => {
          const binEnd = b.bin.endsWith("]") ? "]" : ")";
          const gap = b.gap === null || b.gap === undefined
            ? "—"
            : `${(Number(b.gap) * 100).toFixed(1)} pp`;
          return `
      <tr>
        <td class="mono">[${asPercent(b.low)}, ${asPercent(b.high)}${binEnd}</td>
        <td class="mono">${b.n}</td>
        <td class="mono">${asPercent(b.pred_mean)}</td>
        <td class="mono">${asPercent(b.hit_rate)}</td>
        <td class="mono">${asPercent(b.win_rate)}</td>
        <td class="mono">${gap}</td>
        <td>${
          b.sufficient_sample
            ? '<span class="badge ok">n ≥ ' + data.min_calibration_band_n + "</span>"
            : '<span class="badge warn">low n</span>'
        }</td>
      </tr>`
        }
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

  async function loadHoldoutReadiness() {
    const checkButton = $("#btn-check-holdout");
    const runButton = $("#btn-run-holdout");
    const badge = $("#holdout-readiness-badge");
    const status = $("#holdout-readiness-status");
    const details = $("#holdout-readiness-details");
    checkButton.disabled = true;
    runButton.disabled = true;
    badge.className = "badge muted";
    badge.textContent = "CHECKING";
    status.textContent = "Checking season completeness and running a non-persistent forecast preflight...";
    details.replaceChildren();
    try {
      const readiness = await api("/api/holdout/readiness?league_code=E0");
      state.holdoutReadiness = readiness;
      runButton.disabled = !readiness.can_run;
      badge.className = `badge ${readiness.can_run ? "ok" : readiness.status === "already_evaluated" ? "warn" : "muted"}`;
      badge.textContent = readiness.can_run ? "READY" : readiness.status === "already_evaluated" ? "ALREADY RUN" : "BLOCKED";
      status.textContent = readiness.can_run
        ? `Ready for ${readiness.target_seasons.join(", ")}: ${readiness.n_matches} matches, ${readiness.n_forecasts} forecasts.`
        : `Holdout disabled: ${readiness.blockers.length} blocker(s).`;
      const summary = [
        `Config hash: ${readiness.config_hash}`,
        `Completed seasons: ${readiness.season_readiness.filter((season) => season.complete).length}; holdout target: ${readiness.target_seasons.join(", ") || "not selected"}`,
        `Forecast-time odds coverage: ${(Number(readiness.forecast_odds_coverage || 0) * 100).toFixed(1)}%`,
        ...readiness.season_readiness.map((season) =>
          `${season.season}: ${season.complete ? "complete" : "incomplete"} — ${season.finished_matches}/${season.total_matches} results, ${season.open_matches} open fixtures${season.reasons.length ? ` (${season.reasons.join("; ")})` : ""}`
        ),
        ...readiness.blockers.map((item) => `BLOCKER: ${item}`),
        ...readiness.warnings.map((item) => `WARNING: ${item}`),
      ];
      summary.forEach((item) => {
        const li = document.createElement("li");
        li.textContent = item;
        details.appendChild(li);
      });
    } catch (error) {
      state.holdoutReadiness = null;
      badge.className = "badge warn";
      badge.textContent = "CHECK FAILED";
      status.textContent = error.message;
      runButton.disabled = true;
    } finally {
      checkButton.disabled = false;
    }
  }

  async function runHoldout() {
    const readiness = state.holdoutReadiness;
    if (!readiness || !readiness.can_run) return;
    const target = readiness.target_seasons.join(", ");
    const confirmed = window.confirm(
      `Run the one-shot E0 model-accuracy holdout for ${target} using config ${readiness.config_hash}? ` +
      "This writes holdout forecasts and an audit record. It cannot be rerun from the site."
    );
    if (!confirmed) return;
    const button = $("#btn-run-holdout");
    button.disabled = true;
    $("#holdout-readiness-status").textContent = "Rechecking readiness and running the one-shot holdout...";
    try {
      const result = await api("/api/actions/backtest", {
        method: "POST",
        body: JSON.stringify({ league_code: "E0", run_kind: "holdout" }),
      });
      $("#action-output").textContent = JSON.stringify(result, null, 2);
      toast("Holdout completed; the audit record is now locked to this config hash.");
    } catch (error) {
      toast(error.message, true);
    } finally {
      await loadHoldoutReadiness();
    }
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
      await loadRecommendations();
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
    loadRecommendations().catch(() => {});
  });

  $("#league-selector").addEventListener("change", (e) => {
    state.selectedLeague = e.target.value;
    state.recommendationPage = 0;
    $("#action-league-label").textContent = state.selectedLeague;
    loadForecasts().catch(() => {});
    loadCalibration().catch(() => {});
    loadRecommendations().catch(() => {});
    loadMatchNavigation().catch(() => {});
  });

  $("#match-season-selector").addEventListener("change", (e) => {
    state.selectedSeason = e.target.value;
    loadMatchNavigation().catch((err) => toast(err.message, true));
  });

  $("#back-to-fixtures").addEventListener("click", () => {
    $("#match-detail").classList.add("hidden");
    $("#match-navigation").classList.remove("hidden");
  });

  $("#player-projection-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!state.selectedMatchId) return;
    const form = event.currentTarget;
    const formData = new FormData(form);
    const market = String(formData.get("market"));
    const personId = String(formData.get("person_id")).trim();
    const rawLine = String(formData.get("line_value")).trim();
    const parsedLine = rawLine ? Number(rawLine) : null;
    if (parsedLine !== null && (!Number.isFinite(parsedLine) || parsedLine < 0)) {
      toast("The line must be a finite non-negative number.", true);
      return;
    }
    const lines = parsedLine === null ? {} : { [market]: parsedLine };
    const status = $("#player-projection-status");
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    status.textContent = "Calculating from games before the fixture cutoff...";
    try {
      const result = await api(`/api/matches/${state.selectedMatchId}/player-projections`, {
        method: "POST",
        body: JSON.stringify({
          person_id: personId,
          markets: [market],
          lines,
        }),
      });
      const projection = result.projections[0];
      status.textContent = projection.status === "insufficient_data"
        ? `Insufficient data: ${projection.training_games} eligible games; five are required.`
        : result.disclaimer;
      const tbody = $("#player-projections-table tbody");
      tbody.replaceChildren();
      const cells = [
        projection.player_name || projection.player_id,
        projection.market,
        projection.projected_value === null ? "—" : Number(projection.projected_value).toFixed(2),
        projection.probability_over === null ? "—" : `${(Number(projection.probability_over) * 100).toFixed(1)}%`,
        projection.probability_under === null ? "—" : `${(Number(projection.probability_under) * 100).toFixed(1)}%`,
        projection.probability_push === null ? "—" : `${(Number(projection.probability_push) * 100).toFixed(1)}%`,
        `${projection.training_games} games`,
      ];
      const row = document.createElement("tr");
      cells.forEach((value) => {
        const cell = document.createElement("td");
        cell.textContent = value;
        row.appendChild(cell);
      });
      tbody.appendChild(row);
      $("#player-projection-results").classList.remove("hidden");
    } catch (error) {
      status.textContent = error.message;
      toast(error.message, true);
    } finally {
      button.disabled = false;
    }
  });

  $$(".model-view-tab").forEach((button) => {
    button.addEventListener("click", () => {
      $$(".model-view-tab").forEach((item) => item.classList.remove("active"));
      button.classList.add("active");
      state.selectedModelView = button.dataset.modelView;
      loadMatchDetail().catch((err) => toast(err.message, true));
    });
  });

  $$(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      $$(".tab").forEach((t) => t.classList.remove("active"));
      $$(".tab-panel").forEach((p) => p.classList.remove("active"));
      tab.classList.add("active");
      $(`#tab-${tab.dataset.tab}`).classList.add("active");
      if (tab.dataset.tab === "recommended") loadRecommendations().catch((err) => toast(err.message, true));
      if (tab.dataset.tab === "matches") loadMatchNavigation().catch((err) => toast(err.message, true));
      if (tab.dataset.tab === "forecasts") loadForecasts().catch((err) => toast(err.message, true));
      if (tab.dataset.tab === "controls") loadHoldoutReadiness();
      if (tab.dataset.tab === "calibration") loadCalibration().catch(() => {});
      if (tab.dataset.tab === "audit") loadAudit().catch(() => {});
    });
  });

  $("#refresh-forecasts").addEventListener("click", () => loadForecasts().catch((e) => toast(e.message, true)));
  $("#refresh-recommendations").addEventListener("click", () => loadRecommendations().catch((e) => toast(e.message, true)));
  $("#recommendation-model-view").addEventListener("change", () => loadRecommendations().catch((e) => toast(e.message, true)));
  $("#btn-check-holdout").addEventListener("click", () => loadHoldoutReadiness());
  $("#btn-run-holdout").addEventListener("click", () => runHoldout());
  $("#forecast-source").addEventListener("change", () => loadForecasts().catch(() => {}));
  $("#model-view-filter").addEventListener("change", () => loadForecasts().catch(() => {}));
  $("#market-filter").addEventListener("change", () => loadForecasts().catch(() => {}));
  $("#selection-filter").addEventListener("change", () => loadForecasts().catch(() => {}));
  $("#probability-filter").addEventListener("change", () => loadForecasts().catch(() => {}));
  $("#odds-filter").addEventListener("change", () => loadForecasts().catch(() => {}));
  $("#date-filter").addEventListener("change", () => loadForecasts().catch(() => {}));
  $("#refresh-cal").addEventListener("click", () => loadCalibration().catch((e) => toast(e.message, true)));
  $("#cal-source").addEventListener("change", () => loadCalibration().catch(() => {}));
  $("#refresh-audit").addEventListener("click", () => loadAudit().catch((e) => toast(e.message, true)));
  $("#btn-score-forecasts").addEventListener("click", () =>
    runWithBusy("#btn-score-forecasts", "Scoring finished live forecasts without changing their stored probabilities...", async () => {
      const result = await api("/api/actions/score", {
        method: "POST",
        body: JSON.stringify({ league_code: state.selectedLeague }),
      });
      setOutput(result);
      await loadCalibration();
      await loadOverview();
      toast(`Scored ${result.scored_count} finished forecast rows; predictions remain unchanged.`);
    })
  );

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
      setOutput({
        ...res,
        next_step: "Odds synced. Re-run the forecast now so each forecast uses the new odds snapshot.",
      });
      toast("Odds synced — re-run the forecast to refresh displayed odds");
      await loadOverview();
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
      setOutput(res); toast("Forecast & scoring completed"); await loadOverview(); await loadForecasts(); await loadRecommendations();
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
  loadOverview().then(async () => {
    await loadRecommendations();
    await loadForecasts();
    await loadMatchNavigation();
    if (window.location.pathname === "/how-it-works") {
      $$(".tab").forEach((tab) => tab.classList.toggle("active", tab.dataset.tab === "docs"));
      $$(".tab-panel").forEach((panel) => panel.classList.toggle("active", panel.id === "tab-docs"));
    }
  }).catch(() => showLogin());
})();
