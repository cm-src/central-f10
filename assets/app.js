/**
 * Central Basket - Matchschema
 * Dynamic schedule from games.json
 */

(function() {
  'use strict';

  // State
  let gamesData = [];
  let updatedTimestamp = null;
  let currentFilter = 'all';
  let currentDateFilter = 'upcoming';
  let searchQuery = '';
  let currentTheme = 'light'; // 'light' or 'dark'
  let liveTimer = null; // "Pågår" refresh interval, paused when tab hidden
  let followedTeams = new Set(); // team slugs the user follows ("Mina lag")
  let nextMatchGame = null; // game shown in the hero, or null
  let countdownTimer = null; // re-labels the hero countdown every minute

  // DOM Elements
  const searchInput = document.getElementById('searchInput');
  const filterChips = document.getElementById('filterChips');
  let chips = document.querySelectorAll('.chip'); // Will be updated after dynamic build
  const segments = document.querySelectorAll('.segment');
  const gamesContainer = document.getElementById('gamesContainer');
  const matchCount = document.getElementById('matchCount');
  const updatedText = document.getElementById('updatedText');
  const emptyState = document.getElementById('emptyState');
  const clearFiltersBtn = document.getElementById('clearFilters');
  const sectionHeader = document.querySelector('.section-header');
  const downloadsSection = document.querySelector('.downloads-section');
  const downloadsTitle = document.getElementById('downloadsTitle');
  const downloadsInfoScope = document.getElementById('downloadsInfoScope');
  const downloadTsvBtn = document.getElementById('downloadTsv');
  const downloadIcsBtn = document.getElementById('downloadIcs');
  const themeToggle = document.getElementById('themeToggle');

  // Narrow viewports (tablet/mobile/landscape) where chips would wrap and
  // consume too much vertical space. Matches the existing CSS breakpoints:
  // (max-width: 1024px) tablet OR (max-height: 500px) landscape. Comma = OR.
  const NARROW_MQ = window.matchMedia('(max-width: 1024px), (max-height: 500px)');

  /**
   * Initialize the application
   */
  async function init() {
    try {
      initTheme();
      // Follows must be known before the chips are built, or the "Mina lag"
      // option is missing until the next render.
      followedTeams = loadFollowed();
      await loadGames();
      pruneFollowed();
      buildFilterChips();
      applyUrlState(); // an explicit link wins over the stored follows
      attachEventListeners();
      syncFilterUI(); // reflect the favorite as the active filter + render its star
      updateDownloadsTitle();
      renderGames();
      // Refresh live "Pågår" state periodically, only while the tab is visible
      startLiveTimer();
      startCountdownTimer();
      document.addEventListener('visibilitychange', () => {
        if (document.hidden) {
          stopLiveTimer();
        } else {
          updateLiveState();
          startLiveTimer();
        }
      });
    } catch (error) {
      console.error('Failed to load games:', error);
      if (matchCount) matchCount.textContent = '';
      showError('Kunde inte ladda matchdata. Försök igen senare.');
    }
  }

  /**
   * Initialize theme from localStorage
   */
  function initTheme() {
    try {
      const savedTheme = localStorage.getItem('theme');
      if (savedTheme === 'light' || savedTheme === 'dark') {
        currentTheme = savedTheme;
      } else {
        // No saved preference - check system preference
        const prefersDark = window.matchMedia('(prefers-color-scheme: dark)').matches;
        currentTheme = prefersDark ? 'dark' : 'light';
      }
      applyTheme(currentTheme);
    } catch (e) {
      console.warn('Could not access localStorage:', e);
      currentTheme = 'light';
      applyTheme('light');
    }
  }

  /**
   * Apply theme to document
   */
  function applyTheme(theme) {
    // The class lives on <html>: theme-init.js sets it before first paint, and
    // the CSS tokens hang off that element.
    const root = document.documentElement;
    root.classList.toggle('dark-mode', theme === 'dark');
    root.style.colorScheme = theme === 'dark' ? 'dark' : 'light';
    // Light mode is default (no class needed)

    // Update toggle button state
    if (themeToggle) {
      const isDark = theme === 'dark';
      themeToggle.setAttribute('aria-pressed', isDark);
      themeToggle.setAttribute('title', isDark ? 'Mörkt läge - Klicka för ljust' : 'Ljust läge - Klicka för mörkt');
      themeToggle.setAttribute('aria-label', isDark ? 'Mörkt läge - Klicka för ljust' : 'Ljust läge - Klicka för mörkt');
    }
  }

  /**
   * Toggle theme - save to localStorage
   */
  function toggleTheme() {
    // Toggle between light and dark
    currentTheme = currentTheme === 'dark' ? 'light' : 'dark';

    try {
      localStorage.setItem('theme', currentTheme);
    } catch (e) {
      console.warn('Could not save theme to localStorage:', e);
    }

    applyTheme(currentTheme);
  }

  /**
   * Load games from JSON
   */
  async function loadGames() {
    const response = await fetch('./data/games.json');
    if (!response.ok) {
      throw new Error(`HTTP ${response.status}`);
    }
    const data = await response.json();
    gamesData = data.games || [];
    updatedTimestamp = data.updated || null;

    // Build filter chips dynamically from team data
    buildFilterChips();
    renderUpdated();
  }

  /**
   * Render the timestamp in Swedish timezone.
   *
   * It reports the last time the schedule *changed* — a new game, a moved one,
   * or a result that just came in — not the last time the pipeline ran. The
   * generator skips writing when the games array is unchanged, so the sentence
   * is literally true: an update happened at that moment.
   */
  function renderUpdated() {
    if (!updatedText || !updatedTimestamp) return;
    const date = new Date(updatedTimestamp);
    if (isNaN(date.getTime())) return;
    const formatted = new Intl.DateTimeFormat('sv-SE', {
      timeZone: 'Europe/Stockholm',
      day: 'numeric', month: 'short', year: 'numeric',
      hour: '2-digit', minute: '2-digit'
    }).format(date);
    updatedText.textContent = `Spelschemat uppdaterades ${formatted}`;
  }

  /**
   * Build the team filter control from unique teams in games data.
   * On narrow viewports with more than two teams, render a compact native
   * <select> dropdown instead of chips to save vertical space. Otherwise
   * render the chip row (also used unchanged when there are ≤2 teams).
   */
  function buildFilterChips() {
    if (!filterChips) return;

    const teams = sortedTeams();

    // With 0–1 teams the filter is redundant (Alla == the only team). Hide it.
    if (teams.length <= 1) {
      filterChips.innerHTML = '';
      filterChips.classList.add('is-hidden');
      chips = document.querySelectorAll('.chip');
      return;
    }
    filterChips.classList.remove('is-hidden');

    if (NARROW_MQ.matches && teams.length > 2) {
      // Dropdown: "Alla" option first, then one option per team.
      // Wrapped so CSS can draw a theme-aware chevron (select elements don't
      // support ::before/::after).
      let html = '<div class="select-wrap">';
      // Leading icon mirrors the search field's icon, giving the dropdown the
      // same [icon][value] shape. aria-hidden: the select's aria-label covers SR.
      html += '<svg class="select-icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>';
      html += '<select class="team-select" aria-label="Filtrera efter lag">';
      html += '<option value="all">Alla</option>';
      if (followedTeams.size > 0) {
        html += `<option value="mine">Mina lag (${followedTeams.size})</option>`;
      }
      teams.forEach(({ slug, display }) => {
        html += `<option value="${escapeHtml(slug)}">${escapeHtml(display)}</option>`;
      });
      html += '<option value="__follow">+ Följ lag…</option>';
      html += '</select>';
      html += '</div>';
      filterChips.innerHTML = html;
      filterChips.querySelector('.team-select').value = currentFilter;
    } else {
      // Chips: "Alla" chip first, then team chips
      let html = '<button class="chip chip-active" data-filter="all" aria-pressed="true">Alla</button>';
      if (followedTeams.size > 0) {
        html += `<button class="chip chip-mine" data-filter="mine" aria-pressed="false">Mina lag (${followedTeams.size})</button>`;
      }
      teams.forEach(({ slug, display }) => {
        html += `<button class="chip" data-filter="${escapeHtml(slug)}" aria-pressed="false">${escapeHtml(display)}</button>`;
      });
      filterChips.innerHTML = html;
    }

    // Refresh chip reference for delegation (empty in dropdown mode)
    chips = document.querySelectorAll('.chip');
    checkChipOverflow();
  }

  /**
   * Attach event listeners
   */
  function attachEventListeners() {
    if (searchInput) {
      let debounceTimer;
      searchInput.addEventListener('input', (e) => {
        clearTimeout(debounceTimer);
        debounceTimer = setTimeout(() => handleSearch(e), 200);
      });
    }

    // Delegation on the persistent filter container: one set of listeners
    // covers both chips (click) and the dropdown (change) across re-renders,
    // so swapping control on breakpoint change needs no re-binding.
    if (filterChips) {
      filterChips.addEventListener('click', (e) => {
        const chip = e.target.closest('.chip');
        if (chip) selectFromGroup(chip, 'chip');
      });
      filterChips.addEventListener('change', (e) => {
        if (e.target.matches('.team-select')) {
          // The last option is an action, not a filter: open the dialog and
          // put the select back where it was.
          if (e.target.value === '__follow') {
            e.target.value = currentFilter;
            openFollowDialog();
            return;
          }
          currentFilter = e.target.value;
          updateDownloadsTitle();
          syncFilterUI();
          renderGames();
        }
      });
    }

    segments.forEach(segment => {
      segment.addEventListener('click', handleSegmentClick);
    });

    if (clearFiltersBtn) {
      clearFiltersBtn.addEventListener('click', clearFilters);
    }

    if (themeToggle) {
      themeToggle.addEventListener('click', toggleTheme);
    }

    const openFollow = document.getElementById('openFollow');
    if (openFollow) openFollow.addEventListener('click', openFollowDialog);

    const followDialog = document.getElementById('followDialog');
    if (followDialog) {
      followDialog.addEventListener('close', () => {
        if (followDialog.returnValue === 'save') commitFollowChoices();
      });
    }

    const heroIcs = document.getElementById('nextMatchIcs');
    if (heroIcs) heroIcs.addEventListener('click', downloadNextMatchIcs);

    const heroShare = document.getElementById('nextMatchShare');
    if (heroShare) heroShare.addEventListener('click', shareNextMatch);

    if (downloadTsvBtn) {
      downloadTsvBtn.addEventListener('click', handleDownloadTsv);
    }

    if (downloadIcsBtn) {
      downloadIcsBtn.addEventListener('click', handleDownloadIcs);
    }

    const downloadsInfoToggle = document.getElementById('downloadsInfoToggle');
    const downloadsInfo = document.getElementById('downloadsInfo');
    if (downloadsInfoToggle && downloadsInfo) {
      const setInfo = (open) => {
        downloadsInfo.hidden = !open;
        downloadsInfoToggle.setAttribute('aria-expanded', String(open));
      };
      downloadsInfoToggle.addEventListener('click', () => setInfo(downloadsInfo.hidden));
      document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && !downloadsInfo.hidden) {
          setInfo(false);
          downloadsInfoToggle.focus();
        }
      });
    }

    // Check chip overflow for landscape mode fade indicator
    checkChipOverflow();
    let resizeRaf = 0;
    window.addEventListener('resize', () => {
      if (resizeRaf) return;
      resizeRaf = requestAnimationFrame(() => {
        resizeRaf = 0;
        checkChipOverflow();
      });
    });

    // Re-render the team control when crossing the narrow/wide breakpoint,
    // keeping the active filter in sync. Fires only on crossover, not resize.
    NARROW_MQ.addEventListener('change', () => {
      buildFilterChips();
      syncFilterUI();
    });
  }

  /**
   * Check if filter chips overflow and add indicator class
   */
  function checkChipOverflow() {
    const chipsEl = document.querySelector('.filter-chips');
    if (!chipsEl) return;
    // The rail scrolls on one line, so mark it whenever chips are cut off
    // (one extra pixel of tolerance for sub-pixel layout).
    const overflows = chipsEl.scrollWidth - chipsEl.clientWidth > 1;
    chipsEl.classList.toggle('has-overflow', overflows);
  }

  /**
   * Filters live in the URL so a parent can bookmark or share a view:
   * ?lag=du19vinrod, ?datum=alla, ?q=enköping.
   */
  function applyUrlState() {
    const params = new URLSearchParams(location.search);

    const lag = params.get('lag');
    const mineIsUsable = lag === 'mine' && followedTeams.size > 0;
    if (lag && (lag === 'all' || mineIsUsable || teamExists(lag))) {
      currentFilter = lag;
    }
    if (params.get('datum') === 'alla') {
      currentDateFilter = 'all';
    }
    const q = params.get('q');
    if (q) {
      searchQuery = q;
      if (searchInput) searchInput.value = q;
    }
  }

  function syncUrl() {
    const params = new URLSearchParams();
    if (currentFilter !== 'all') params.set('lag', currentFilter);
    if (currentDateFilter !== 'upcoming') params.set('datum', 'alla');
    const q = String(searchQuery || '').trim();
    if (q) params.set('q', q);

    const qs = params.toString();
    const next = `${location.pathname}${qs ? `?${qs}` : ''}`;
    if (next !== `${location.pathname}${location.search}`) {
      history.replaceState(null, '', next);
    }
  }

  /**
   * Handle search input
   */
  function handleSearch(e) {
    searchQuery = e.target.value;
    renderGames();
  }

  /**
   * Select one option within a filter group: update the corresponding state
   * (currentFilter / currentDateFilter), then sync the DOM to match.
   */
  function selectFromGroup(el, group) {
    let listOriginChanged = false;
    if (group === 'chip') {
      currentFilter = el.dataset.filter;
      updateDownloadsTitle();
    } else {
      listOriginChanged = currentDateFilter !== el.dataset.date;
      currentDateFilter = el.dataset.date;
    }
    syncFilterUI();
    renderGames();
    if (listOriginChanged) scrollListToTop();
  }

  /**
   * "Kommande" and "Alla" start the list at different points in the season, so
   * the old scroll offset points at nothing in the new view — and on the
   * shorter Kommande list it lies past the end, which drops the reader in the
   * footer. Bring the list back under the sticky bars, but leave the page
   * alone when its top is already on screen.
   */
  function scrollListToTop() {
    if (!sectionHeader || sectionHeader.classList.contains('is-hidden')) return;
    // Only the bars that are actually pinned right now may cover the list: the
    // filter bar drops out of the stack on phones (max-width: 640px).
    const pinnedBottom = [document.querySelector('.header'), document.querySelector('.filter-section')]
      .filter(el => el && getComputedStyle(el).position === 'sticky')
      .reduce((bottom, el) => Math.max(bottom, el.getBoundingClientRect().bottom), 0);
    const delta = sectionHeader.getBoundingClientRect().top - pinnedBottom - 8;
    if (delta >= 0) return;
    const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    window.scrollTo({ top: window.scrollY + delta, behavior: reduceMotion ? 'auto' : 'smooth' });
  }

  /**
   * Derive active classes and aria-pressed from currentFilter / currentDateFilter.
   * Single source of truth — avoids the DOM classes drifting out of sync with
   * the state on each click.
   */
  function syncFilterUI() {
    // Dropdown mode: selection state is implicit via the option value.
    const teamSelect = document.querySelector('.team-select');
    if (teamSelect) teamSelect.value = currentFilter;

    chips.forEach(chip => {
      const active = chip.dataset.filter === currentFilter;
      chip.classList.toggle('chip-active', active);
      chip.setAttribute('aria-pressed', String(active));
    });
    segments.forEach(segment => {
      const active = segment.dataset.date === currentDateFilter;
      segment.classList.toggle('segment-active', active);
      segment.setAttribute('aria-pressed', String(active));
    });

  }

  /**
   * Handle segment click
   */
  function handleSegmentClick(e) {
    selectFromGroup(e.currentTarget, 'segment');
  }

  /**
   * Clear all filters
   */
  function clearFilters() {
    searchQuery = '';
    if (searchInput) searchInput.value = '';
    currentFilter = 'all';
    currentDateFilter = 'upcoming';
    syncFilterUI();
    updateDownloadsTitle();
    renderGames();
    scrollListToTop();
  }

  /**
   * Today's date as YYYY-MM-DD in Europe/Stockholm.
   * Venue dates in games.json carry a Stockholm offset, so game.start.slice(0,10)
   * is the venue date — comparable directly to this.
   */
  function todayStockholmDate() {
    return new Intl.DateTimeFormat('sv-SE', {
      timeZone: 'Europe/Stockholm',
      year: 'numeric', month: '2-digit', day: '2-digit'
    }).format(new Date());
  }

  /**
   * Fold a string for search: lowercase, strip diacritics (a user typing
   * "vinrod" must find "Vinröd"), unify dashes and collapse whitespace.
   * Uses NFD so any accent is stripped, not just the Swedish three.
   */
  function foldText(value) {
    return String(value || '')
      .normalize('NFD')
      .replace(/[\u0300-\u036f]/g, '')
      .toLowerCase()
      .replace(/[\u2010-\u2015]/g, '-')
      .replace(/\s+/g, ' ')
      .trim();
  }

  /**
   * Filter games based on current filters
   */
  function getFilteredGames() {
    // Today's date in Swedish timezone (venue dates in games.json are Europe/Stockholm)
    const todayStockholm = todayStockholmDate();
    const query = foldText(searchQuery);

    return gamesData.filter(game => {
      // Team filter — "mine" is the followed set, not a single team
      const teamMatch = currentFilter === 'all'
        || (currentFilter === 'mine' ? followedTeams.has(game.team) : game.team === currentFilter);

      // Date filter - "Kommande" means today and onwards (compare Stockholm dates)
      let dateMatch = true;
      if (currentDateFilter === 'upcoming' && game.start) {
        // game.start is ISO with Stockholm offset; slice(0,10) is the venue date
        dateMatch = game.start.slice(0, 10) >= todayStockholm;
      }

      // Search filter (folded, so diacritics and dashes do not matter)
      const searchMatch = !query ||
        foldText(game.game).includes(query) ||
        foldText(game.location).includes(query) ||
        foldText(game.teamDisplay).includes(query) ||
        foldText(game.teamFull).includes(query);

      return teamMatch && dateMatch && searchMatch;
    });
  }

  /** Kickoff-or-end instant of a game, for "is it still ahead of us" checks. */
  function gameEndMs(game) {
    const end = game.end ? new Date(game.end).getTime() : NaN;
    const start = game.start ? new Date(game.start).getTime() : NaN;
    return isNaN(end) ? start : end;
  }

  /** Soonest game in the given set that has not finished yet. */
  function findNextMatch(games) {
    const now = Date.now();
    return games
      .filter(game => game.start && gameEndMs(game) >= now)
      .sort((a, b) => new Date(a.start) - new Date(b.start))[0] || null;
  }

  /**
   * The hero answers "when is the next match?" without scanning. It is hidden
   * when nothing is ahead, when the next game is more than 60 days away (nothing
   * to hurry about), or when a filter excludes every upcoming game.
   */
  function renderNextMatch() {
    const hero = document.getElementById('nextMatch');
    if (!hero) return;

    const game = findNextMatch(getFilteredGames());
    nextMatchGame = game;

    const farAway = game && new Date(game.start).getTime() - Date.now() > 60 * 24 * 3600 * 1000;
    if (!game || farAway) {
      hero.classList.add('is-hidden');
      return;
    }

    hero.classList.remove('is-hidden');
    document.getElementById('nextMatchTitle').textContent = game.game;
    document.getElementById('nextMatchMeta').textContent =
      `${formatDate(game.start.slice(0, 10))} · ${formatTime(game.start, game.end)} · ${game.location} · ${game.teamDisplay}`;
    updateCountdown();
  }

  function updateCountdown() {
    const el = document.getElementById('nextMatchCountdown');
    if (!el) return;
    el.textContent = nextMatchGame ? formatCountdown(nextMatchGame.start) : '';
  }

  function startCountdownTimer() {
    if (countdownTimer) return;
    countdownTimer = setInterval(updateCountdown, 60000);
  }

  /** Add just the hero's match to the user's calendar. */
  function downloadNextMatchIcs() {
    if (!nextMatchGame) return;
    try {
      const ics = generateICS([nextMatchGame]);
      downloadBlob(ics, `match-${nextMatchGame.id}.ics`, 'text/calendar;charset=utf-8');
      showToast('Kalenderfil skapad');
    } catch (error) {
      // Never fail silently: a broken export must say so.
      console.error('Could not build the calendar file:', error);
      showToast('Kunde inte skapa kalenderfilen');
    }
  }

  /**
   * Share the next match via the native sheet where it exists, else copy a
   * deep link that reproduces the current filter.
   */
  async function shareNextMatch() {
    if (!nextMatchGame) return;
    const text = `${nextMatchGame.game} — ${formatDate(nextMatchGame.start.slice(0, 10))} ` +
      `${formatTime(nextMatchGame.start, nextMatchGame.end)}, ${nextMatchGame.location}`;
    const url = `${location.origin}${location.pathname}?lag=${encodeURIComponent(nextMatchGame.team)}`;

    try {
      if (navigator.share) {
        await navigator.share({ title: 'Central F10 – matchschema', text, url });
        return;
      }
      await navigator.clipboard.writeText(`${text}\n${url}`);
      showToast('Länk kopierad');
    } catch (error) {
      // The share sheet throws when the user cancels; nothing to report.
      if (error && error.name !== 'AbortError') console.warn('Share failed:', error);
    }
  }

  /**
   * Render games
   */
  function renderGames() {
    const filtered = getFilteredGames();

    // Show/hide sections based on results
    if (filtered.length === 0) {
      // "Mina lag" with nothing ahead is not a filter mistake — say so, and
      // offer the way out, instead of the generic "no matches" copy.
      const title = emptyState.querySelector('.empty-title');
      const description = emptyState.querySelector('.empty-description');
      const mineEmpty = currentFilter === 'mine';
      if (title) title.textContent = mineEmpty ? 'Inga kommande matcher för dina lag' : 'Inga matcher hittades';
      if (description) {
        description.textContent = mineEmpty
          ? 'Säsongen kan vara slut, eller så behöver du följa fler lag.'
          : 'Prova att ändra dina filter eller sökord';
      }
      if (clearFiltersBtn) clearFiltersBtn.textContent = mineEmpty ? 'Visa alla matcher' : 'Rensa filter';

      // Hide main content sections (and stop the count claiming to load)
      if (matchCount) matchCount.textContent = '';
      if (sectionHeader) sectionHeader.classList.add('is-hidden');
      gamesContainer.innerHTML = '';
      gamesContainer.classList.add('is-hidden');

      // Show empty state, hide downloads (nothing to download)
      emptyState.classList.remove('is-hidden');
      if (downloadsSection) downloadsSection.classList.add('is-hidden');
      renderNextMatch();
      syncUrl();
      return;
    }

    // Show main content sections
    if (sectionHeader) sectionHeader.classList.remove('is-hidden');
    gamesContainer.classList.remove('is-hidden');
    emptyState.classList.add('is-hidden');
    // Ensure downloads section is visible
    if (downloadsSection) downloadsSection.classList.remove('is-hidden');

    // Update match count
    if (matchCount) {
      matchCount.textContent = `${filtered.length} ${filtered.length === 1 ? 'match' : 'matcher'}`;
    }
    updateDownloadsTitle();

    // Resolve the hero, then list every match: the schedule is the complete
    // answer to "when do we play", so the upcoming fixture the hero features
    // stays in it too.
    renderNextMatch();

    const rows = filtered;
    // Render HTML
    gamesContainer.innerHTML = [...groupByDay(rows)]
      .map(([date, games]) => renderDayGroup(date, games))
      .join('');

    // Apply team colors via CSS custom property (CSP-safe: no inline style attributes)
    gamesContainer.querySelectorAll('.game-card').forEach(card => {
      const color = card.dataset.color;
      if (color) card.style.setProperty('--team-color', color);
    });

    // Mark any game currently in progress
    updateLiveState();

    // The URL mirrors the view
    syncUrl();
  }

  /**
   * Toggle the "Pågår" state on cards whose start–end window contains now.
   * Runs after each render and on a 30s interval; only flips classes, no re-render.
   */
  function updateLiveState() {
    const now = Date.now();
    gamesContainer.querySelectorAll('.game-card').forEach(card => {
      const start = Number(card.dataset.start);
      const end = Number(card.dataset.end);
      const inProgress = start && end && now >= start && now < end;
      card.classList.toggle('is-live', inProgress);
    });
  }

  function startLiveTimer() {
    if (liveTimer) return;
    liveTimer = setInterval(updateLiveState, 30000);
  }

  function stopLiveTimer() {
    if (!liveTimer) return;
    clearInterval(liveTimer);
    liveTimer = null;
  }

  /** Group sorted games into consecutive days, preserving order. */
  function groupByDay(games) {
    const days = new Map();
    for (const game of games) {
      const date = game.start ? game.start.slice(0, 10) : 'unknown';
      if (!days.has(date)) days.set(date, []);
      days.get(date).push(game);
    }
    return days;
  }

  /**
   * One day of games.
   *
   * The header is sticky, so while a day scrolls the date stays on screen and
   * the grouping is self-evident — no divider, no repeated dates inside rows.
   */
  function renderDayGroup(dateStr, games) {
    const label = dateStr === 'unknown' ? 'Okänt datum' : formatDate(dateStr);
    const isToday = dateStr !== 'unknown' && dateStr === todayStockholmDate();
    const id = `dag-${dateStr}`;

    return `
      <section class="day-group" aria-labelledby="${id}">
        <h3 class="day-header" id="${id}">
          <span class="day-name">${escapeHtml(label)}</span>
          ${isToday ? '<span class="day-today">Idag</span>' : ''}
        </h3>
        ${games.map(game => renderGameCard(game)).join('')}
      </section>
    `;
  }

  /**
   * Render a game card
   *
   * @param {object} game - Game record from games.json
   * @param {string} [dateLabel] - Shown inline for single-game days, which carry
   *   no divider of their own.
   */
  /**
   * Which side of the fixture are we on?
   *
   * The club name is the reliable signal: "Central Vit – Duvbo Vit" is ours on
   * the left even though both sides say "Vit". Colour words alone are ambiguous
   * whenever the opponent wears the same colour, which is why several played
   * games had a score but no chip: the side could not be decided.
   */
  const CLUB_TOKENS = ['central'];

  function sideOfFixture(game) {
    const words = (value) =>
      foldText(value).split(/[^a-z0-9åäö]+/i).filter(word => word.length >= 3);

    const separator = game.game.includes(' - ') ? ' - ' : (game.game.includes(' – ') ? ' – ' : null);
    if (!separator) return null;
    const [home, away] = game.game.split(separator, 2);

    // 1. Exactly one side names our club -> that is us.
    const hasClub = (side) => CLUB_TOKENS.some(token => foldText(side).includes(token));
    const homeIsClub = hasClub(home);
    const awayIsClub = hasClub(away);
    if (homeIsClub !== awayIsClub) return homeIsClub ? 'home' : 'away';

    // 2. Both sides are ours (an internal derby) or neither is named: fall back
    //    to the team's own words, which then pick out the right side.
    const ours = new Set(words(game.teamFull || ''));
    if (!ours.size) return null;
    const overlap = (side) => words(side).filter(word => ours.has(word)).length;
    const homeScore = overlap(home);
    const awayScore = overlap(away);
    if (homeScore === awayScore) return null;
    return homeScore > awayScore ? 'home' : 'away';
  }

  /** Score, and whether it went our way, for a game that has one. */
  function resultVerdict(game) {
    if (!game.score) return null;
    const side = sideOfFixture(game);
    if (!side) return null;

    const ours = side === 'home' ? game.score.home : game.score.away;
    const theirs = side === 'home' ? game.score.away : game.score.home;
    return {
      label: `${game.score.home}–${game.score.away}`,
      verdict: ours > theirs ? 'win' : (ours < theirs ? 'loss' : 'draw'),
    };
  }

  function renderGameCard(game) {
    const color = isValidCssColor(game.teamColor) ? game.teamColor : '#6B7280';
    const timeStr = formatTime(game.start, game.end);
    const safeUrl = sanitizeUrl(game.url);
    // A near-white kit ("Vit") needs an outlined badge and strip; measure the
    // colour instead of matching '#ffffff', so a paper-white token works too.
    const contrastAttr = isLightColor(color) ? ' data-contrast="light"' : '';
    // The day header states the date; repeating it in every row was the part
    // that made the grouping unreadable.
    const dateMeta = '';
    // Absolute timestamps for the live-state interval (timezone-correct vs Date.now())
    const startMs = game.start ? new Date(game.start).getTime() : '';
    const endMs = game.end ? new Date(game.end).getTime() : '';

    return `
      <article class="game-card" data-color="${color}"${contrastAttr} data-start="${startMs}" data-end="${endMs}">
        <div class="team-strip"></div>
        <time class="game-time" datetime="${escapeHtml(game.start || '')}">
          <span class="game-time-start">${formatClock(game.start)}</span>
          <span class="game-time-end">${formatClock(game.end)}</span>
        </time>
        <div class="game-card-content">
          <div class="game-card-left">
            <h3 class="game-title">${
              safeUrl
                ? `<a class="row-link" href="${safeUrl}" target="_blank" rel="noopener noreferrer">${escapeHtml(game.game)}<span class="visually-hidden"> — matchdetaljer hos Profixio</span></a>`
                : escapeHtml(game.game)
            }</h3>
            <div class="game-meta">
              <div class="meta-item">
                <a href="${buildGoogleMapsSearchUrl(game.location)}" target="_blank" rel="noopener noreferrer" class="location-link" aria-label="Öppna ${escapeHtml(game.location)} i Google Maps" title="Öppna i Google Maps">
                  <svg class="meta-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"></path><circle cx="12" cy="10" r="3"></circle></svg>
                  <span class="meta-text">${escapeHtml(game.location)}</span>
                </a>
              </div>
              <div class="meta-item${dateMeta ? '' : ' is-time-only'}">
                <svg class="meta-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="2" ry="2"></rect><line x1="16" y1="2" x2="16" y2="6"></line><line x1="8" y1="2" x2="8" y2="6"></line><line x1="3" y1="10" x2="21" y2="10"></line></svg>
                ${dateMeta}<span class="meta-text meta-time">${timeStr}</span>
              </div>
            </div>
          </div>
          <div class="game-card-right">
            ${resultChipHtml(game)}
            <span class="team-badge"${contrastAttr}>${escapeHtml(game.teamDisplay)}</span>
            <span class="live-badge"><span class="live-dot"></span>Pågår</span>
            ${safeUrl ? `<span class="row-chevron" aria-hidden="true">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"></polyline></svg>
            </span>` : ''}
          </div>
        </div>
      </article>
    `;
  }

  /** Result chip markup, or an empty string for games without a score. */
  function resultChipHtml(game) {
    const result = resultVerdict(game);
    if (!result) return '';
    const labels = {
      win: ['Vinst', 'V'],
      loss: ['Förlust', 'F'],
      draw: ['Oavgjort', 'O'],
    }[result.verdict];
    return `<span class="result-chip is-${result.verdict}">` +
      `<span class="result-verdict">` +
      `<span class="rv-full">${labels[0]}</span>` +
      `<span class="rv-short" aria-hidden="true">${labels[1]}</span>` +
      `</span>${result.label}</span>`;
  }

  /**
   * Format date string
   */
  function formatDate(dateStr) {
    if (dateStr === 'unknown') return 'Okänt datum';
    const date = new Date(dateStr);
    return date.toLocaleDateString('sv-SE', {
      timeZone: 'Europe/Stockholm',
      weekday: 'short',
      day: 'numeric',
      month: 'short',
      year: 'numeric'
    });
  }

  /**
   * Format short date (e.g., "16/11 12:45") pinned to Stockholm, so a viewer
   * abroad sees venue time rather than their own.
   */
  function formatShortDate(date) {
    const parts = new Intl.DateTimeFormat('sv-SE', {
      timeZone: 'Europe/Stockholm',
      day: '2-digit', month: '2-digit',
      hour: '2-digit', minute: '2-digit', hour12: false
    }).formatToParts(date);
    const get = (type) => parts.find(p => p.type === type)?.value || '';
    return `${get('day')}/${get('month')} ${get('hour')}:${get('minute')}`;
  }

  /**
   * Kickoff clock (HH:MM) pinned to Stockholm, for the time rail.
   */
  function formatClock(isoString) {
    if (!isoString) return '';
    const d = new Date(isoString);
    if (isNaN(d.getTime())) return '';
    return d.toLocaleTimeString('sv-SE', {
      timeZone: 'Europe/Stockholm', hour: '2-digit', minute: '2-digit', hour12: false
    });
  }

  /**
   * Human countdown to a kickoff: "om 25 min", "om 3 tim", "imorgon",
   * "om 6 dagar". Empty once the match has started.
   */
  function formatCountdown(isoString) {
    const start = new Date(isoString).getTime();
    if (isNaN(start)) return '';
    const diff = start - Date.now();
    if (diff <= 0) return '';
    const minutes = Math.round(diff / 60000);
    if (minutes < 60) return `om ${Math.max(minutes, 1)} min`;
    const hours = Math.round(minutes / 60);
    if (hours < 24) return `om ${hours} tim`;
    const days = Math.round(hours / 24);
    return days === 1 ? 'imorgon' : `om ${days} dagar`;
  }

  /**
   * Format time range, pinned to Stockholm. Every date and time on the page
   * refers to venue time; letting the browser localise the clock while the
   * date label stays Swedish produced mismatched cards for viewers abroad.
   */
  function formatTime(start, end) {
    if (!start) return 'Tid TBD';
    const startDate = new Date(start);
    const endDate = end ? new Date(end) : null;
    const opts = { timeZone: 'Europe/Stockholm', hour: '2-digit', minute: '2-digit', hour12: false };

    const startStr = startDate.toLocaleTimeString('sv-SE', opts);
    const endStr = endDate ? endDate.toLocaleTimeString('sv-SE', opts) : '';

    return endStr ? `${startStr}–${endStr}` : startStr;
  }

  /**
   * Escape HTML
   */
  function escapeHtml(str) {
    if (!str) return '';
    const div = document.createElement('div');
    div.textContent = str;
    return div.innerHTML;
  }

  /**
   * Validate a CSS colour for safe inline style injection.
   * Only allows 6-digit hex colours (e.g. #6E1A48).
   */
  function isValidCssColor(value) {
    return /^#[0-9A-Fa-f]{6}$/.test(value);
  }

  /**
   * Perceived brightness test for kit colours: "Vit" and other near-white kits
   * need an outlined strip/badge, because a white marker on a white card is
   * invisible. WCAG relative luminance with a threshold that puts #FBF9F7 and
   * #FFFFFF on the light side and every saturated kit on the dark side.
   */
  function isLightColor(hex) {
    if (!isValidCssColor(hex)) return false;
    const toLinear = (c) => {
      const v = parseInt(c, 16) / 255;
      return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
    };
    const r = toLinear(hex.slice(1, 3));
    const g = toLinear(hex.slice(3, 5));
    const b = toLinear(hex.slice(5, 7));
    return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.6;
  }

  /**
   * Sanitize a URL for safe use in href attributes.
   * Only allows http:// and https:// protocols to prevent javascript: URLs.
   */
  function sanitizeUrl(url) {
    if (!url) return '';
    try {
      const parsed = new URL(url);
      if (parsed.protocol === 'http:' || parsed.protocol === 'https:') return url;
    } catch { /* invalid URL */ }
    return '';
  }

  /**
   * Build a Google Maps search URL using the official Maps URLs API.
   * @param {string} query - The search query (e.g., venue name)
   * @returns {string} - Google Maps URL
   * @see https://developers.google.com/maps/documentation/urls/get-started
   */
  function buildGoogleMapsSearchUrl(query) {
    const baseUrl = 'https://www.google.com/maps/search/';
    const params = new URLSearchParams();

    // api=1 is required for proper Universal Links support on mobile
    params.set('api', '1');
    // Use 'query' parameter for search (official parameter name)
    params.set('query', query);

    return `${baseUrl}?${params.toString()}`;
  }

  /**
   * Show an accessible toast notification instead of alert().
   */
  function showToast(message) {
    // Remove any existing toast
    const existing = document.querySelector('.toast');
    if (existing) existing.remove();

    const toast = document.createElement('div');
    toast.className = 'toast';
    toast.setAttribute('role', 'alert');
    toast.textContent = message;
    document.body.appendChild(toast);

    // Auto-dismiss after 3 seconds
    setTimeout(() => {
      toast.classList.add('toast-exit');
      toast.addEventListener('animationend', () => toast.remove());
    }, 3000);
  }

  /**
   * Show error message
   */
  function showError(message) {
    if (gamesContainer) {
      gamesContainer.innerHTML = `
        <div class="error-state">
          <p>${escapeHtml(message)}</p>
        </div>
      `;
    }
  }

  /**
   * Update downloads section title based on current filter
   */
  /**
   * Describe what the export buttons will actually contain.
   *
   * They export the *current view*, not the whole season — a distinction the old
   * "Ladda ner alla matcher" heading actively contradicted whenever a filter or
   * the Kommande toggle was active. The scope is stated once, in the info panel.
   */
  function updateDownloadsTitle() {
    if (!downloadsTitle) return;

    const games = getFilteredGames();
    const count = games.length;
    const plural = count === 1 ? 'matchen' : `de ${count} matcherna`;

    const scope = [currentDateFilter === 'all' ? 'Alla matcher' : 'Kommande matcher'];
    if (currentFilter === 'mine') {
      scope.push(`Mina lag (${followedTeams.size})`);
    } else if (currentFilter !== 'all') {
      scope.push(getTeamDisplayName(currentFilter));
    }

    downloadsTitle.textContent = count === 1 ? 'Ladda ner 1 match' : `Ladda ner ${count} matcher`;
    if (downloadsInfoScope) {
      downloadsInfoScope.textContent = scope.join(' · ');
    }
    if (downloadTsvBtn) {
      downloadTsvBtn.title = `Excel/TSV (kalkylblad) med ${plural} som visas`;
    }
    if (downloadIcsBtn) {
      downloadIcsBtn.title =
        `Kalenderfil (ICS) med ${plural} som visas — importeras i Google Kalender, Outlook eller Apple Kalender`;
    }
  }

  /**
   * Get display name for a team slug
   */
  function getTeamDisplayName(teamSlug) {
    for (const game of gamesData) {
      if (game.team === teamSlug && game.teamDisplay) {
        return game.teamDisplay;
      }
    }
    return teamSlug;
  }

  /**
   * Follow model.
   *
   * A parent can have children in two teams at once (the same girls play DU17
   * and DU19), so following is a *set*, not a single favourite. The set lives
   * in localStorage and drives the "mine" filter. Legacy single-favourite
   * values are migrated on first load, not discarded.
   */
  function loadFollowed() {
    try {
      const raw = localStorage.getItem('followTeams');
      if (raw) {
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed)) {
          return new Set(parsed.filter(slug => typeof slug === 'string' && slug));
        }
      }
      // Migrate the old single favourite instead of losing it. This runs before
      // the schedule is loaded, so validity is checked by pruneFollowed().
      const legacy = localStorage.getItem('favoriteTeam');
      if (legacy) return new Set([legacy]);
    } catch (e) {
      console.warn('Could not read followed teams:', e);
    }
    return new Set();
  }

  function saveFollowed() {
    try {
      localStorage.setItem('followTeams', JSON.stringify([...followedTeams]));
      localStorage.removeItem('favoriteTeam'); // migrated or obsolete
    } catch (e) {
      console.warn('Could not save followed teams:', e);
    }
  }

  /**
   * Teams from the schedule, in natural reading order.
   *
   * Sorting by slug produced an arbitrary list (du17vit vs du17vinrod puts the
   * white kit before the maroon one for no reason a parent can see). Sorting by
   * the display name with a Swedish collator and numeric handling gives
   * DU17 VR, DU17 Vit, DU19 Gul, DU19 VR, DU19 Vit — grouped by age group,
   * then by name.
   */
  function sortedTeams() {
    const bySlug = new Map();
    gamesData.forEach(game => {
      if (game.team && !bySlug.has(game.team)) {
        bySlug.set(game.team, game.teamDisplay || game.team);
      }
    });
    const collator = new Intl.Collator('sv-SE', { numeric: true, sensitivity: 'base' });
    return [...bySlug]
      .map(([slug, display]) => ({ slug, display }))
      .sort((a, b) => collator.compare(a.display, b.display));
  }

  /** Is this slug still one of ours? Deep links can name a team that left. */
  function teamExists(slug) {
    return gamesData.some(game => game.team === slug);
  }

  /** Slugs of every team present in the data. */
  function teamsInData() {
    return new Set(gamesData.map(game => game.team).filter(Boolean));
  }

  function teamLabel(slug) {
    for (const game of gamesData) {
      if (game.team === slug && game.teamDisplay) return game.teamDisplay;
    }
    return slug;
  }

  /** Drop follows for teams that no longer appear in the schedule. */
  function pruneFollowed() {
    const known = teamsInData();
    const stale = [...followedTeams].filter(slug => !known.has(slug));
    if (!stale.length) return;
    stale.forEach(slug => followedTeams.delete(slug));
    saveFollowed();
  }

  function isFollowing(slug) {
    return followedTeams.has(slug);
  }

  function renderFollowList() {
    const list = document.getElementById('followList');
    if (!list) return;
    const teams = sortedTeams();
    list.innerHTML = teams.length
      ? teams
          .map(({ slug, display }) => `
              <label class="follow-option">
                <input type="checkbox" value="${escapeHtml(slug)}"${isFollowing(slug) ? ' checked' : ''}>
                <span>${escapeHtml(display)}</span>
                <span class="follow-slug">${escapeHtml(slug)}</span>
              </label>`)
          .join('')
      : '<p class="follow-hint">Inga lag i schemat.</p>';
  }

  function openFollowDialog() {
    const dialog = document.getElementById('followDialog');
    if (!dialog || typeof dialog.showModal !== 'function') return;
    renderFollowList();
    dialog.showModal();
  }

  function commitFollowChoices() {
    const list = document.getElementById('followList');
    if (!list) return;
    followedTeams = new Set(
      [...list.querySelectorAll('input[type="checkbox"]')]
        .filter(input => input.checked)
        .map(input => input.value)
    );
    saveFollowed();
    if (currentFilter === 'mine' && followedTeams.size === 0) currentFilter = 'all';
    buildFilterChips();
    syncFilterUI();
    renderGames();
  }

    /**
   * Format a Date as an iCalendar UTC stamp (YYYYMMDDTHHMMSSZ).
   *
   * UTC is the only form every client agrees on: a bare TZID reference without
   * a VTIMEZONE component is ignored by Outlook and some Android clients, which
   * then shift or float the event.
   */
  function formatICSUtc(isoString) {
    if (!isoString) return '';
    const d = new Date(isoString);
    if (isNaN(d.getTime())) return '';
    const p = (n) => String(n).padStart(2, '0');
    return `${d.getUTCFullYear()}${p(d.getUTCMonth() + 1)}${p(d.getUTCDate())}T` +
      `${p(d.getUTCHours())}${p(d.getUTCMinutes())}${p(d.getUTCSeconds())}Z`;
  }

  /**
   * Fold a content line at 75 octets without splitting a UTF-8 sequence, as
   * RFC 5545 requires. Continuation lines start with a single space.
   */
  function foldICSLine(line) {
    const encoder = new TextEncoder();
    if (encoder.encode(line).length <= 75) return line;

    const out = [];
    let current = '';
    let bytes = 0;
    for (const char of line) {
      const size = encoder.encode(char).length;
      if (bytes + size > 75) {
        out.push(current);
        current = ' ';
        bytes = 1;
      }
      current += char;
      bytes += size;
    }
    out.push(current);
    return out.join('\r\n');
  }

  /**
   * Generate ICS calendar content from games
   */
  function generateICS(games) {
    const lines = [
      'BEGIN:VCALENDAR',
      'VERSION:2.0',
      'PRODID:-//Central Basket//Matchschema//SV',
      'CALSCALE:GREGORIAN',
      'METHOD:PUBLISH'
    ];
    const dtstamp = formatICSUtc(new Date().toISOString());

    for (const game of games) {
      const uid = `central-${game.id}`;
      const summary = escapeICS(`[${game.teamDisplay}] ${game.game}`);
      const location = escapeICS(game.location);
      const dtstart = formatICSUtc(game.start);
      const dtend = formatICSUtc(game.end);

      lines.push('BEGIN:VEVENT');
      lines.push(`UID:${uid}`);
      lines.push(`DTSTAMP:${dtstamp}`);
      lines.push(`SUMMARY:${summary}`);
      lines.push(`LOCATION:${location}`);
      if (dtstart) lines.push(`DTSTART:${dtstart}`);
      if (dtend) lines.push(`DTEND:${dtend}`);
      if (game.url) lines.push(`URL:${escapeICS(game.url)}`);
      lines.push('END:VEVENT');
    }

    lines.push('END:VCALENDAR');
    return lines.map(foldICSLine).join('\r\n');
  }

  /**
   * Generate TSV content from games
   */
  function generateTSV(games) {
    const header = 'Lag\tMatch\tPlats\tStarttid\tSluttid\tURL';
    const rows = games
      .sort((a, b) => new Date(a.start) - new Date(b.start))
      .map(game => {
        const start = game.start ? formatShortDate(new Date(game.start)) : '';
        const end = game.end ? formatShortDate(new Date(game.end)) : '';
        return `${game.teamDisplay}\t${game.game}\t${game.location}\t${start}\t${end}\t${game.url}`;
      });
    return header + '\n' + rows.join('\n');
  }

  /**
   * Escape special characters for ICS format
   */
  function escapeICS(text) {
    if (!text) return '';
    return text
      .replace(/\\/g, '\\\\')
      .replace(/;/g, '\\;')
      .replace(/,/g, '\\,')
      .replace(/\n/g, '\\n');
  }

  /**
   * Download blob as file
   */
  function downloadBlob(content, filename, mimeType) {
    const blob = new Blob([content], { type: mimeType });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
  }

  /**
   * Handle TSV download
   */
  function handleDownloadTsv() {
    const filtered = getFilteredGames();
    if (filtered.length === 0) {
      showToast('Inga matcher att ladda ner');
      return;
    }

    try {
      const tsv = generateTSV(filtered);
      const filename = currentFilter === 'all'
        ? 'matcher.tsv'
        : `matcher-${currentFilter}.tsv`;
      downloadBlob(tsv, filename, 'text/tab-separated-values;charset=utf-8');
    } catch (error) {
      console.error('Could not build the TSV export:', error);
      showToast('Kunde inte skapa filen');
    }
  }

  /**
   * Handle ICS download
   */
  function handleDownloadIcs() {
    const filtered = getFilteredGames();
    if (filtered.length === 0) {
      showToast('Inga matcher att ladda ner');
      return;
    }

    try {
      const ics = generateICS(filtered);
      const filename = currentFilter === 'all'
        ? 'kalender.ics'
        : `kalender-${currentFilter}.ics`;
      downloadBlob(ics, filename, 'text/calendar;charset=utf-8');
    } catch (error) {
      console.error('Could not build the calendar export:', error);
      showToast('Kunde inte skapa kalenderfilen');
    }
  }

  // Initialize when DOM is ready
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  // Register service worker for PWA
  if ('serviceWorker' in navigator) {
    window.addEventListener('load', () => {
      navigator.serviceWorker.register('./sw.js')
        .then((reg) => {
          // Check for updates every 30 minutes
          setInterval(() => {
            reg.update();
          }, 30 * 60 * 1000);
        })
        .catch((err) => console.error('SW registration failed:', err));
    });
  }
})();