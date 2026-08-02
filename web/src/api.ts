// Typed client for the open /api/ui control-panel endpoints.

const BASE = "/api/ui";

export interface DeviceInfo {
  device_id: string;
  device_type: string;
}

export interface Meta {
  modes: string[];
  collage_counts: number[];
  collage_count_default: number;
  photo_collage_max: number;
}

export interface Status {
  device_id: string;
  device_type?: string;
  mode: string;
  interval_minutes: number;
  night_mode_enabled: boolean;
  is_night_now: boolean;
  manual_override: boolean;
  overlay_enabled: boolean;
  collage_enabled: boolean;
  collage_count: number;
  last_seen: string | null;
  last_wake_reason: string | null;
  last_image_id: string | null;
  next_image_id: string | null;
  battery_percent: number | null;
  queue_pending: number;
  queue_ready: number;
  presence: string | null;
}

export interface Favorite {
  image_id: string;
  title: string | null;
  created_at: string;
}

export interface StatsSummary {
  hours: number;
  samples: number;
  total_samples: number;
  battery_min: number | null;
  battery_max: number | null;
  battery_avg: number | null;
  battery_drain_mv: number | null;
  rssi_avg: number | null;
  wifi_ms_avg: number | null;
  post_ms_avg: number | null;
  draw_cycles: number;
  idle_cycles: number;
  draw_awake_avg: number | null;
  draw_ms_avg: number | null;
  draw_download_avg: number | null;
  draw_render_avg: number | null;
  idle_awake_avg: number | null;
  draws: number;
  sleeps: number;
  noops: number;
}

export interface StatsRecord {
  created_at: string;
  action: string | null;
  mode: string | null;
  wake_reason: string | null;
  battery_percent: number | null;
  battery_mv: number | null;
  wifi_rssi: number | null;
  firmware_version: string | null;
  next_wake_seconds: number | null;
  is_night: number | null;
  wifi_ms: number | null;
  post_ms: number | null;
  download_ms: number | null;
  draw_ms: number | null;
  awake_ms: number | null;
  render_ms: number | null;
}

export interface StatsResponse {
  device_id: string;
  days: number;
  summary: StatsSummary;
  records: StatsRecord[];
}

// --- Listening history (global: one turntable, not per device) --------------

/** One recognized track, spanning its first to last recognition. */
export interface Play {
  id: number;
  started_at: string;
  ended_at: string;
  title: string;
  artist: string | null;
  album: string | null;
  year: string | null;
  label: string | null;
  genre: string | null;
  cover_id: string | null;
  confidence: number | null;
  duration_seconds: number;
  /** Album Shazam actually reported, when we attributed the track elsewhere. */
  corrected_from: string | null;
}

/** An album spin: consecutive plays of the same record. */
export interface SessionEntry {
  album: string | null;
  artist: string | null;
  cover_id: string | null;
  year: string | null;
  started_at: string;
  ended_at: string;
  duration_seconds: number;
  track_count: number;
  tracks: Play[];
  /** Whether the shelf identified this spin, rather than trusting Shazam. */
  from_shelf: boolean;
}

export interface NowPlaying {
  play: Play;
  session: SessionEntry | null;
  track_number: number;
}

export interface TopArtist {
  label: string;
  value: number;
  seconds: number;
}

export interface TopAlbum {
  album: string;
  artist: string | null;
  cover_id: string | null;
  year: string | null;
  spins: number;
  tracks: number;
  seconds: number;
}

export interface MusicStats {
  days: number;
  spins: number;
  tracks: number;
  unique_albums: number;
  unique_artists: number;
  listening_seconds: number;
  per_day: { label: string; value: number }[];
  top_artists: TopArtist[];
  top_albums: TopAlbum[];
}

/** One unbroken sitting: however many records, with no real break between. */
export interface LongestSession {
  started_at: string;
  ended_at: string;
  duration_seconds: number;
  album_count: number;
  track_count: number;
  albums: { album: string | null; artist: string | null; cover_id: string | null }[];
}

/** How much a record has actually been played, all-time. */
export interface ShelfPlays {
  spins: number;
  tracks: number;
  seconds: number;
  first: string | null;
  last: string | null;
}

export interface ShelfRecord {
  album: string;
  artist: string | null;
  aliases: string[];
  key: string;
  year: number | null;
  tracks: string[];
  alt_tracks: string[];
  label: string | null;
  format: string | null;
  discs: number;
  mb_release_group: string | null;
  mb_release: string | null;
  has_cover: boolean;
  /** Whether the catalogue has been consulted about this record yet. */
  enriched: boolean;
  plays: ShelfPlays | null;
}

/** The collection, as records plus the editable text form of the same thing. */
export interface ShelfPayload {
  text: string;
  records: ShelfRecord[];
  path: string | null;
}

/** A possible answer to a catalogue search, before it joins the shelf. */
export interface Candidate {
  id: string;
  album: string;
  artist: string;
  year: number | null;
  type: string | null;
}

export interface ShelfEdit {
  album?: string;
  artist?: string | null;
  aliases?: string[];
  release_group_id?: string | null;
  refresh?: boolean;
}

/** All-time figures, deliberately independent of the range filter. */
export interface MusicRecords {
  spins: number;
  tracks: number;
  listening_seconds: number;
  /** Groove length traced by the stylus, in metres. */
  stylus_metres: number;
  /** That distance as a share of the Earth's circumference. */
  earth_percent: number;
  since: string | null;
  longest_session: LongestSession | null;
}

export class ApiError extends Error {}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(BASE + path, init);
  } catch {
    throw new ApiError("Network error - is the backend reachable?");
  }
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      if (body && typeof body.detail === "string") detail = body.detail;
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(detail);
  }
  const ctype = res.headers.get("content-type") || "";
  if (ctype.includes("application/json")) return (await res.json()) as T;
  return undefined as T;
}

function post<T = unknown>(path: string, body?: unknown): Promise<T> {
  return request<T>(path, {
    method: "POST",
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

export const api = {
  meta: () => request<Meta>("/meta"),
  devices: () => request<{ devices: DeviceInfo[] }>("/devices").then((r) => r.devices),
  status: (id: string) => request<Status>(`/devices/${id}/status`),
  stats: (id: string, days: number) =>
    request<StatsResponse>(`/devices/${id}/stats?days=${days}`),
  previewUrl: (id: string) => `${BASE}/devices/${id}/preview.png?t=${Date.now()}`,
  currentUrl: (id: string) => `${BASE}/devices/${id}/current.png?t=${Date.now()}`,
  favoriteUrl: (id: string, imageId: string) =>
    `${BASE}/devices/${id}/favorites/${imageId}.png`,
  favorites: (id: string) =>
    request<{ favorites: Favorite[] }>(`/devices/${id}/favorites`).then(
      (r) => r.favorites,
    ),
  addFavorite: (id: string, imageId: string) =>
    post(`/devices/${id}/favorite`, { image_id: imageId }),
  removeFavorite: (id: string, imageId: string) =>
    post(`/devices/${id}/unfavorite`, { image_id: imageId }),

  setMode: (id: string, name: string) => post(`/devices/${id}/mode`, { name }),
  setInterval: (id: string, minutes: number) =>
    post(`/devices/${id}/interval`, { minutes }),
  setNight: (id: string, enabled: boolean) => post(`/devices/${id}/night`, { enabled }),
  setOverlay: (id: string, enabled: boolean) =>
    post(`/devices/${id}/overlay`, { enabled }),
  setCollage: (id: string, enabled: boolean) =>
    post(`/devices/${id}/collage`, { enabled }),
  setCollageCount: (id: string, count: number) =>
    post(`/devices/${id}/collage_count`, { count }),
  next: (id: string) => post(`/devices/${id}/next`),
  skip: (id: string) =>
    post<{ ok: boolean; skipped: boolean; regenerated: boolean }>(
      `/devices/${id}/skip`,
    ),
  clear: (id: string) => post(`/devices/${id}/clear`),
  sendText: (id: string, text: string) => post(`/devices/${id}/text`, { text }),
  sendQr: (id: string, payload: string) => post(`/devices/${id}/qr`, { payload }),
  uploadImages: (id: string, files: File[]) => {
    const form = new FormData();
    for (const file of files) form.append("files", file);
    return request<{ ok: boolean; kind: string }>(`/devices/${id}/image`, {
      method: "POST",
      body: form,
    });
  },

  music: {
    now: () => request<{ now: NowPlaying | null }>("/music/now").then((r) => r.now),
    sessions: (days: number, limit = 100) =>
      request<{ sessions: SessionEntry[] }>(
        `/music/sessions?days=${days}&limit=${limit}`,
      ).then((r) => r.sessions),
    history: (days: number, limit = 200) =>
      request<{ plays: Play[] }>(`/music/history?days=${days}&limit=${limit}`).then(
        (r) => r.plays,
      ),
    stats: (days: number) => request<MusicStats>(`/music/stats?days=${days}`),
    records: () => request<MusicRecords>("/music/records"),
    shelf: () => request<ShelfPayload>("/music/shelf"),
    saveShelf: (text: string) =>
      request<ShelfPayload>("/music/shelf", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      }),
    searchCatalogue: (q: string, artist = "") =>
      request<{ results: Candidate[] }>(
        `/music/catalogue/search?q=${encodeURIComponent(q)}` +
          `&artist=${encodeURIComponent(artist)}`,
      ).then((r) => r.results),
    addRecord: (body: {
      album: string;
      artist?: string | null;
      aliases?: string[];
      release_group_id?: string | null;
    }) =>
      request<{ record: ShelfRecord; shelf: ShelfPayload }>(
        "/music/shelf/records",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
      ),
    editRecord: (key: string, body: ShelfEdit) =>
      request<{ record: ShelfRecord; shelf: ShelfPayload }>(
        `/music/shelf/records/${encodeURIComponent(key)}`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
      ),
    removeRecord: (key: string) =>
      request<{ shelf: ShelfPayload }>(
        `/music/shelf/records/${encodeURIComponent(key)}`,
        { method: "DELETE" },
      ),
    // Covers are immutable per album id, so this URL is deliberately stable
    // (no cache-buster) -- the browser should reuse them across renders.
    coverUrl: (coverId: string) => `${BASE}/music/cover/${coverId}.jpg`,
    candidateCoverUrl: (releaseGroupId: string) =>
      `${BASE}/music/catalogue/cover/${releaseGroupId}.jpg`,
  },
};
