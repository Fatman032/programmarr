const BASE = '/api';

// A readable message for a failed response: FastAPI's string `detail`, the
// `msg` parts of a 422's `detail` list, else the body text, else `HTTP nnn`.
export async function errorMessage(res: Response): Promise<string> {
  const text = await res.text().catch(() => '');
  try {
    const detail = JSON.parse(text)?.detail;
    if (typeof detail === 'string' && detail.trim()) return detail;
    if (Array.isArray(detail)) {
      const msgs = detail
        .map((d) => (d && typeof d.msg === 'string' ? d.msg : ''))
        .filter(Boolean);
      if (msgs.length) return msgs.join('; ');
    }
  } catch {
    // not JSON — fall through to the raw text
  }
  return text.trim() || `HTTP ${res.status}`;
}

async function req<T>(path: string, opts?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    headers: { 'Content-Type': 'application/json', ...opts?.headers },
    ...opts,
  });
  if (!res.ok) throw new Error(await errorMessage(res));
  return res.json();
}

export const api = {
  getConfig: () => req<Record<string, any>>('/config'),
  saveConfig: (data: Record<string, any>) =>
    req('/config', { method: 'POST', body: JSON.stringify(data) }),
  getConfigStatus: () =>
    req<{ configured: boolean; has_tmdb: boolean; has_auth: boolean; servers?: ('plex' | 'jellyfin')[] }>('/config/status'),

  getStatus: () =>
    req<{ tunarr: ConnStatus; plex: ConnStatus; jellyfin?: ConnStatus; servers?: ('plex' | 'jellyfin')[] }>('/status'),
  // Tests credentials the user has typed but not yet saved — onboarding needs to
  // validate before writing, or a typo'd URL produces a green "Setup complete".
  testConnection: (data: {
    tunarr_url?: string; tunarr_username?: string; tunarr_password?: string;
    plex_url?: string; plex_token?: string;
    jellyfin_url?: string; jellyfin_api_key?: string;
  }) =>
    req<{ tunarr?: ConnStatus; plex?: ConnStatus; jellyfin?: ConnStatus }>('/test-connection', {
      method: 'POST', body: JSON.stringify(data),
    }),
  updateCheck: (current: string) =>
    req<UpdateInfo>(`/update-check?current=${encodeURIComponent(current)}`),
  getTunarrChannels: () => req<TunarrChannel[]>('/tunarr/channels'),
  getGuide: () => req<Guide>('/guide'),
  getFillerLists: () => req<FillerList[]>('/tunarr/filler-lists'),

  getChannels: () => req<ChannelsFile>('/channels'),
  // The in-progress Planner draft (compose + AI extras), distinct from the deployed /channels.
  getDraft: () => req<ChannelsFile>('/pipeline/draft'),
  updateChannels: (data: object) =>
    req('/channels', { method: 'PUT', body: JSON.stringify(data) }),
  getChannel: (n: number) => req<Channel>(`/channels/${n}`),
  updateChannel: (n: number, ch: object) =>
    req(`/channels/${n}`, { method: 'PUT', body: JSON.stringify(ch) }),
  deleteChannel: (n: number) => req(`/channels/${n}`, { method: 'DELETE' }),
  setChannelIcon: (n: number, body: { mode: 'badge' | 'tmdb' | 'custom' | 'clear'; url?: string }) =>
    req<{ ok: boolean; mode: string; url: string }>(`/channels/${n}/icon`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  getLibraryTitles: () => req<string[]>('/library/titles'),
  // Every movie/show with exactly this title, each with a ready-to-save entry.
  lookupLibrary: (title: string, kind?: 'movie' | 'show', server?: 'plex' | 'jellyfin') =>
    req<{ matches: LibraryMatch[] }>(
      `/library/lookup?title=${encodeURIComponent(title)}${kind ? `&kind=${kind}` : ''}${server ? `&server=${server}` : ''}`),

  // What a live rule can be set to (genres, studios, directors, actors, decades as Plex has them, with counts).
  getRuleValues: (rule: string, kind: 'movie' | 'show', server?: 'plex' | 'jellyfin') =>
    req<{ values: RuleValue[] }>(`/library/rule-values?rule=${encodeURIComponent(rule)}&kind=${kind}${server ? `&server=${server}` : ''}`),

  getCsvInfo: () => req<CsvInfo>('/pipeline/csv/info'),
  getFacets: (minItems = 5) => req<LibraryFacets>(`/pipeline/facets?min_items=${minItems}`),
  getProgrammingBlocks: () => req<ProgrammingBlock[]>('/pipeline/programming-blocks'),
  getFranchises: (refresh = false) =>
    req<FranchiseCandidate[]>(`/pipeline/franchises${refresh ? '?refresh=1' : ''}`),
  startTmdbScan: (refresh = false) =>
    req<{ running: boolean; cached: boolean; reason?: string }>(
      `/pipeline/tmdb-scan${refresh ? '?refresh=1' : ''}`,
      { method: 'POST' },
    ),
  tmdbScanStatus: () =>
    req<{ running: boolean; scanned: number; total: number; done: boolean }>(
      '/pipeline/tmdb-scan/status',
    ),
  startTvmazeScan: (refresh = false) =>
    req<{ running: boolean; cached: boolean; reason?: string }>(
      `/pipeline/tvmaze-scan${refresh ? '?refresh=1' : ''}`,
      { method: 'POST' },
    ),
  tvmazeScanStatus: () =>
    req<{ running: boolean; scanned: number; total: number; done: boolean }>(
      '/pipeline/tvmaze-scan/status',
    ),
  getPrompt: (target?: string, prefs?: string, start?: number) => {
    const p = new URLSearchParams();
    if (target) p.set('target', target);
    if (prefs) p.set('preferences', prefs);
    if (start !== undefined && start !== 10) p.set('start', String(start));
    return req<{ content: string }>(`/pipeline/prompt?${p}`);
  },
  buildPrompt: (opts: PromptOptions) =>
    req<{ content: string }>('/pipeline/prompt', {
      method: 'POST',
      body: JSON.stringify(opts),
    }),
  composeChannels: (
    specs: CandidateSpec[],
    start: number,
    opts?: { live?: boolean; commercials?: Commercials; server?: 'plex' | 'jellyfin' },
  ) =>
    req<ComposeResult>('/pipeline/compose', {
      method: 'POST',
      body: JSON.stringify({ specs, start, live: opts?.live, commercials: opts?.commercials, server: opts?.server }),
    }),
  validateText: async (content: string, append = false) => {
    const form = new FormData();
    form.append('content', content);
    if (append) form.append('append', 'true');
    const res = await fetch(`${BASE}/pipeline/validate`, { method: 'POST', body: form });
    return res.json() as Promise<ValidateResult>;
  },
  validateFile: async (file: File, append = false) => {
    const form = new FormData();
    form.append('file', file);
    if (append) form.append('append', 'true');
    const res = await fetch(`${BASE}/pipeline/validate`, { method: 'POST', body: form });
    return res.json() as Promise<ValidateResult>;
  },
  getDiscoverPrompt: (discover = true, curate_pools: string[] = []) =>
    req<{ content: string; start: number; existing_count: number }>('/pipeline/discover-prompt', {
      method: 'POST',
      body: JSON.stringify({ discover, curate_pools }),
    }),

  getLogs: () => req<LogEntry[]>('/logs'),
  getLog: (name: string) => req<{ name: string; content: string }>(`/logs/${name}`),

  // The libraries a scan of ONE server can read (Build Channels' choice); never the other server's.
  getLibraries: (server?: 'plex' | 'jellyfin') => req<PlexLibrary[]>(`/pipeline/libraries${server ? `?server=${server}` : ''}`),
  getCollections: () => req<PlexCollection[]>('/pipeline/collections'),
  applyCollections: (selections: CollectionSelection[]) =>
    req<{ ok: boolean; added: number }>('/pipeline/collections/apply', {
      method: 'POST',
      body: JSON.stringify(selections),
    }),
  applyChannel: (n: number) =>
    req<{ ok: boolean; number: number; program_count: number; notice: ChannelNotice | null }>(
      `/channels/${n}/apply`, { method: 'POST' }),
  // Per channel: what its last update skipped (and why) or found again through a backup number.
  getChannelNotices: () => req<Record<string, ChannelNotice>>('/channel-notices'),
  // Check one channel against the library right now (skipped items, backup-number finds, ambiguous titles).
  getChannelReview: (n: number) => req<ChannelReview>(`/channels/${n}/review`),
  // The same live check for every channel, so the list can flag the ones that need a look.
  getChannelReviews: () => req<Record<string, ChannelReview>>('/channel-reviews'),

  // ── Planner state ──
  // The Planner remembers picks per server (Plex / Jellyfin), so one server's run never restores the other's.
  getPlannerState: (server?: 'plex' | 'jellyfin') =>
    req<PlannerStateFile>(`/pipeline/planner-state${server ? `?server=${server}` : ''}`),
  savePlannerState: (state: PlannerStateFile, server?: 'plex' | 'jellyfin') =>
    req<{ ok: boolean }>(`/pipeline/planner-state${server ? `?server=${server}` : ''}`, {
      method: 'PUT',
      body: JSON.stringify(state),
    }),
  deletePlannerState: (server?: 'plex' | 'jellyfin') =>
    req<{ ok: boolean }>(`/pipeline/planner-state${server ? `?server=${server}` : ''}`, { method: 'DELETE' }),

  // ── Deploy preview (diff without Tunarr writes) ──
  /** Tunarr channels not managed by Programmarr (a Nuke keeps them). readable=false: Tunarr's list couldn't be read. */
  getUnmanagedChannels: () => req<{ readable: boolean; channels: DeployPreviewChannel[] }>('/pipeline/unmanaged-channels'),
  deployPreview: (mode: 'edit' | 'nuke') =>
    req<DeployPreviewResult>('/pipeline/deploy-preview', {
      method: 'POST',
      body: JSON.stringify({ mode }),
    }),

  // ── Surgical deploy (Add/Edit mode) ──
  surgicalDeploy: () =>
    fetch(`${BASE}/pipeline/surgical-deploy`, { method: 'POST' }),

  // ── Live channels (recipes) ──
  previewRecipe: (value: string, order?: string | null, exclude: string[] = [], match: 'title_contains' | 'franchise' = 'title_contains') =>
    req<RecipePreview>('/recipes/preview', {
      method: 'POST',
      body: JSON.stringify({ value, order, exclude, match }),
    }),
  getRecipesStatus: () => req<RecipesStatus>('/recipes/status'),
  runRecipes: (apply: boolean, only?: number) =>
    req<CycleSummary>(
      `/recipes/run?apply=${apply}${only !== undefined ? `&only=${only}` : ''}`,
      { method: 'POST' },
    ),
  pauseRecipes: (paused: boolean) =>
    req<RecipesStatus>(`/recipes/pause?paused=${paused}`, { method: 'POST' }),
  saveRecipeConfig: (enabled: boolean, interval_hours: number) =>
    req<RecipesStatus>('/recipes/config', {
      method: 'POST',
      body: JSON.stringify({ enabled, interval_hours }),
    }),
};

// ── Types ──────────────────────────────────────────────────────────────────────

export interface PlexServer { name: string; url: string; token: string }
export interface ConnStatus {
  ok: boolean; url: string; error?: string;
  version?: string | null;
  // Set when Plex let us in WITHOUT a token (LAN-permissive server), so a
  // green result does not actually vouch for the token.
  token_unverified?: boolean;
  note?: string;
}
export interface UpdateInfo {
  enabled: boolean;
  update_available?: boolean;
  current?: string;
  latest?: string | null;
  name?: string;
  url?: string;
}
export interface TunarrChannel { number: number; name: string; id?: string }
export interface GuideChannel { number: number; name: string; icon?: string | null }
export interface GuideProgramme { number: number; start: string; stop: string; title: string; episode?: string }
export interface Guide { channels: GuideChannel[]; programmes: GuideProgramme[]; error?: string }
export interface FillerList { id: string; name: string; contentCount: number }
export interface LibraryMatch { kind: 'movie' | 'show'; title: string; year: number | null; entry: MovieRef | ShowRef }
// Commercials: a channel can pull from one or more Tunarr filler lists, played in gaps
// between shows (pad_minutes controls the gap size). Absent = commercials off.
// `filler_list_id` is always the first of `filler_list_ids`; channels saved before there
// could be several only have that one.
export interface Commercials {
  filler_list_id: string;
  filler_list_ids?: string[];
  filler_list_name?: string;
  filler_list_names?: string[];
  pad_minutes?: number;
}

/** The filler-list ids a commercials setting names (older saves have only the single id). */
export function commercialListIds(c?: Commercials | null): string[] {
  if (!c) return [];
  const ids = c.filler_list_ids?.length ? c.filler_list_ids : c.filler_list_id ? [c.filler_list_id] : [];
  return ids.filter((id, i) => !!id && ids.indexOf(id) === i);
}

/** The commercials setting for the chosen lists, or undefined when there are none. Lists Tunarr
 *  no longer has are dropped (attaching a missing list would fail), unless the lists couldn't be
 *  loaded at all — then what was chosen is kept as it is. */
export function buildCommercials(ids: string[], lists: FillerList[], padMinutes: number): Commercials | undefined {
  const known = lists.length ? ids.filter((id) => lists.some((f) => f.id === id)) : ids;
  if (!known.length) return undefined;
  return {
    filler_list_id: known[0],
    filler_list_ids: known,
    filler_list_name: lists.find((f) => f.id === known[0])?.name,
    filler_list_names: known.map((id) => lists.find((f) => f.id === id)?.name).filter((n): n is string => !!n),
    pad_minutes: padMinutes,
  };
}
export interface PlaybackSetting { structure: 'interleaved' | 'timeline' | 'list' | 'airdate'; episodes_per_block?: number }
export interface MatchRef { match: 'title_contains'; value: string; order?: string | null; exclude?: string[] }
export interface FranchiseRef { match: 'franchise'; name: string; order?: string | null; exclude?: string[] }
// { movie } / { show }: a title pinned to one media type (a movie and a show can share a title).
// Saved from the Add box they also carry the item's own numbers (`ids`) and `year`, which
// find that exact item even when two things share a title (the two Aladdins).
export interface ItemNumbers { year?: number; ids?: Record<string, string> }
export type MovieRef = { movie: string } & ItemNumbers;
export type ShowRef = { show: string } & ItemNumbers;
// { rule, value }: a live rule asked of Plex on every refresh ("genre" "Animation", "studio" "Pixar",
// "decade" "1980"…). `kind: 'show'` makes it a rule about TV shows; the default is movies.
export interface RuleValue { value: string; label: string; count: number }
export interface RuleRef { rule: 'genre' | 'studio' | 'director' | 'actor' | 'decade'; value: string; kind?: 'show' }
export type ContentItem = string | { collection: string; server?: 'plex' | 'jellyfin' } | MovieRef | ShowRef | MatchRef | FranchiseRef | RuleRef;
export function isRuleRef(c: ContentItem | null | undefined): c is RuleRef {
  return typeof c === 'object' && c !== null && 'rule' in c;
}
/** `{genre: Animation}`, `{studio: Pixar}`, `{tv genre: Comedy}`… as typed into the Add box. */
export function ruleFromText(text: string): RuleRef | null {
  const m = text.trim().match(/^\{(tv[ -])?(genre|studio|director|actor|decade):\s*(.+)\}$/i);
  if (!m) return null;
  const ref: RuleRef = { rule: m[2].toLowerCase() as RuleRef['rule'], value: m[3].trim() };
  if (m[1]) ref.kind = 'show';
  return ref;
}
export function isMatchRef(c: ContentItem): c is MatchRef {
  return typeof c === 'object' && c !== null && 'match' in c;
}
export function isCollectionRef(c: ContentItem): c is { collection: string; server?: 'plex' | 'jellyfin' } {
  return typeof c === 'object' && c !== null && 'collection' in c;
}
export interface ChannelIcon { mode: 'badge' | 'tmdb' | 'custom'; url?: string; pinned?: boolean }
export interface Channel {
  number: number;
  name: string;
  shuffle: 'ordered' | 'shuffle' | 'block';
  content: ContentItem[];
  live?: boolean;
  commercials?: Commercials;
  icon?: ChannelIcon;
  playback?: PlaybackSetting;
  /** The ONE server this channel's content plays from (beta). Set when the channel is made. */
  server?: 'plex' | 'jellyfin';
}

// ── Live channels (recipes) ──
export interface RecipeMatch { title: string; year: number | null }
export interface RecipePreview { value: string; order: string | null; count: number; matches: RecipeMatch[] }
export interface CycleChange { number: number; name: string; added: string[]; added_count: number; removed_count: number; applied: boolean }
export interface CycleSkip { number: number; name: string; reason: string }
export interface CycleSummary {
  time: string; apply: boolean; live: number; changed: number;
  changes: CycleChange[]; skipped: CycleSkip[]; error: string | null;
}
// A plain title that names more than one movie/show: the options (each with the entry that
// pins it) and which one the channel plays right now.
export interface AmbiguousChoice {
  label: string;
  kind: 'movie' | 'show' | null;
  current: number | null;
  options: { kind: 'movie' | 'show'; title: string; year: number | null; entry: MovieRef | ShowRef }[];
}
// A live check of one channel against the library (nothing is written or deployed).
export interface ChannelReview {
  missing_count: number;
  missing: { label: string; why: string }[];   // capped for display; missing_count is the true total
  healed_count: number;
  ambiguous_count: number;
  ambiguous: AmbiguousChoice[];
}
// What the last Apply / auto-update saw. Older ones (before ambiguity was checked) lack the last two fields.
export interface ChannelNotice extends Omit<ChannelReview, 'ambiguous_count' | 'ambiguous'> {
  at: string;
  ambiguous_count?: number;
  ambiguous?: AmbiguousChoice[];
}
export interface ChannelSyncState { checked_at?: string; changed_at?: string; change_summary?: string }
export interface RecipesStatus {
  enabled: boolean; paused: boolean; running: boolean;
  interval_hours: number; next_run_seconds: number | null;
  live_count: number; last_cycle: CycleSummary | null;
  channels: Record<string, ChannelSyncState>;
}
export interface ChannelsFile { channels: Channel[]; orphaned: string[]; suggested_channels: string[] }
export interface CsvInfo {
  exists: boolean;
  rows?: number;
  size?: number;
  modified?: number;
  preview?: string[];
  movies?: number;
  tv_shows?: number;
  skipped_movies?: number;
  skipped_shows?: number;
}
export interface ValidateResult { ok: boolean; count?: number; added?: number; skipped_dupes?: number; error?: string; channels?: Channel[] }

// ── Planner facets + prompt options ──
export interface GenreFacet { display: string; tag: string; count: number }
export interface DecadeFacet { label: string; start: number; end: number; count: number }
export interface GenreDecadeFacet { genre: string; display: string; decade_start: number; decade_label: string; count: number }
export interface BlendFacet { genres: string[]; displays: string[]; count: number }
export interface EntityFacet { value: string; count: number }
export interface TvGenreFacet { genre: string; count: number }
export interface MarathonFacet { title: string; episodes: number; seasons: number }
/** Genres present in BOTH the movie and TV libraries above the TV_MOVIE_MIX_MIN floor. */
export interface TvMovieGenreFacet { genre: string; tv_count: number; movie_count: number }
/** A TMDB-keyword themed channel candidate (computed from the F9 enrichment cache). */
export interface ThemeFacet { name: string; count: number; keyword_ids: number[]; titles: string[] }
export interface LibraryFacets {
  exists: boolean;
  movies?: number;
  tv_shows?: number;
  marathon_count?: number;
  min_items?: number;
  genres?: { canonical: GenreFacet[]; more: GenreFacet[] };
  decades?: DecadeFacet[];
  genre_decade?: GenreDecadeFacet[];
  blends?: BlendFacet[];
  studios?: EntityFacet[];
  directors?: EntityFacet[];
  actors?: EntityFacet[];
  tv_genres?: TvGenreFacet[];
  marathons?: MarathonFacet[];
  tv_movie_genres?: TvMovieGenreFacet[];
  /** TV show counts by TVmaze network, above NETWORK_MIN floor. Empty while the TVmaze scan is running. */
  networks?: EntityFacet[];
  /** TMDB-keyword themed channel candidates. Empty until the TMDB enrichment scan completes. */
  themes?: ThemeFacet[];
  /** Movie counts by Plex Country tag, above COUNTRY_MIN floor. Empty when column absent from CSV (old export). */
  countries?: EntityFacet[];
  /** Movie counts by Plex Mood tag, above MOOD_MIN floor. Empty when column absent. */
  moods?: EntityFacet[];
  /** Movie counts by Plex Style tag, above STYLE_MIN floor. Empty when column absent. */
  styles?: EntityFacet[];
}

// ── Planner v2 candidate composition ──
export type CandidateKind =
  | 'genre' | 'genre_decade' | 'blend' | 'studio' | 'director' | 'actor' | 'tv_genre' | 'marathon'
  | 'tv_movie_mix' | 'network' | 'programming_block' | 'franchise' | 'theme'
  | 'country' | 'mood' | 'style';
export interface CandidateSpec {
  kind: CandidateKind;
  name?: string;
  genre?: string;
  genres?: string[];
  decade_start?: number;
  value?: string;
  /** programming_block: the resolved member titles present in the library. */
  titles?: string[];
  shuffle?: 'ordered' | 'shuffle' | 'block';
  live?: boolean;
}

/** A single member of a franchise (present in the library). */
export interface FranchiseMember { title: string; year: number | null; type: string }
/** A franchise candidate from TMDB belongs_to_collection or Wikidata P179/P8345. */
export interface FranchiseCandidate {
  name: string;
  source: 'tmdb' | 'wikidata';
  members: FranchiseMember[];
}

/** A single programming block from the catalog, enriched with library-present members. */
export interface ProgrammingBlock {
  name: string;
  era: string;
  network: string;
  shows: string[];
  present_shows: string[];
  present_count: number;
}
export interface ComposeResult {
  ok: boolean;
  count: number;
  channels: { number: number; name: string; items: number }[];
  skipped: { name: string; reason: string }[];
}
export interface PromptOptions {
  target?: string;
  preferences?: string;
  start?: number;
  include_genres?: string[];
  exclude_genres?: string[];
  include_decades?: string[];
  exclude_decades?: string[];
  include_types?: string[];
  exclude_types?: string[];
}
export interface PlexLibrary { key: string; title: string; type: 'movie' | 'show'; server?: string }
/** A collection on Plex or Jellyfin (beta); `server` says which. */
export interface PlexCollection { id: string; name: string; count: number; section: string; summary: string; has_poster: boolean; server?: 'plex' | 'jellyfin' }
export interface CollectionSelection { name: string; channel_number: number; include: boolean; server?: 'plex' | 'jellyfin' }
export interface LogEntry { name: string; size: number; modified: number }

/** Persisted Planner intent saved to data/planner_state.json after each Build. */
export interface PlannerStateFile {
  activeGenres: Record<string, boolean>;
  activeDecades: Record<string, boolean>;
  selected: Record<string, CandidateSpec>;
  curate: Record<string, boolean>;
  // batch toggles
  aiExtras: boolean;
  commEnabled: boolean;
  commListId: string | null;    // the first chosen list (older saves only have this one)
  commListIds?: string[];
  commPad: string;
  autoUpdate: boolean;
}

/** A single channel entry in a deploy-preview bucket. */
export interface DeployPreviewChannel { number: number | null; name: string }
/** Result of POST /pipeline/deploy-preview — five named diff buckets. */
export interface DeployPreviewResult {
  create: DeployPreviewChannel[];
  update: DeployPreviewChannel[];
  delete: DeployPreviewChannel[];
  unchanged: DeployPreviewChannel[];
  foreign: DeployPreviewChannel[];
  /** The other server's channels (beta): a run for one server never touches them. */
  other_server?: DeployPreviewChannel[];
  /** Nuke only: Tunarr channels not managed by Programmarr — kept. */
  unmanaged?: DeployPreviewChannel[];
  /** Nuke only: Tunarr's channel list couldn't be read (the Nuke will refuse). */
  unmanaged_unreadable?: boolean;
}

// ── SSE streaming ──────────────────────────────────────────────────────────────

export type StreamEvent =
  | { type: 'start'; cmd: string; log: string }
  | { type: 'line'; text: string }
  | { type: 'done'; returncode: number; log: string };

export async function streamPipeline(
  endpoint: string,
  params: Record<string, string> = {},
  onEvent: (e: StreamEvent) => void,
  body?: unknown,
): Promise<number> {
  const qs = new URLSearchParams(params).toString();
  const url = `${BASE}${endpoint}${qs ? `?${qs}` : ''}`;
  const fetchOpts: RequestInit = { method: 'POST' };
  if (body !== undefined) {
    fetchOpts.body = JSON.stringify(body);
    fetchOpts.headers = { 'Content-Type': 'application/json' };
  }
  const res = await fetch(url, fetchOpts);
  if (!res.ok) throw new Error(await errorMessage(res));
  if (!res.body) throw new Error('No body');

  const reader = res.body.getReader();
  const dec = new TextDecoder();
  let buf = '';
  let code = -1;

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    const parts = buf.split('\n\n');
    buf = parts.pop() ?? '';
    for (const part of parts) {
      const line = part.startsWith('data: ') ? part.slice(6) : part;
      if (!line.trim()) continue;
      try {
        const ev = JSON.parse(line) as StreamEvent;
        onEvent(ev);
        if (ev.type === 'done') code = ev.returncode;
      } catch { /* ignore parse errors */ }
    }
  }
  return code;
}
