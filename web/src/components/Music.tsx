import { useCallback, useEffect, useMemo, useState } from "react";
import {
  api,
  type MusicRecords,
  type MusicStats,
  type NowPlaying,
  type Play,
  type SessionEntry,
  type ShelfPayload,
} from "../api";
import { Card, Stat, Segmented, Button, useLightbox, useToast } from "../ui";
import { BarChart, Donut, Legend, PALETTE, type Slice } from "./charts";
import {
  calendarDate,
  dayHeading,
  dayKey,
  distance,
  duration,
  earthShare,
  hoursTotal,
  relativeTime,
  timeOfDay,
} from "../format";

const RANGES = [
  { value: 7, label: "7d" },
  { value: 30, label: "30d" },
  { value: 365, label: "1y" },
];

const VIEWS = [
  { value: "albums" as const, label: "Albums" },
  { value: "tracks" as const, label: "Tracks" },
];

/** Live card refresh. A side is ~20 min, so this is plenty responsive. */
const NOW_POLL_MS = 30000;

const ARTIST_COLORS = [
  PALETTE.blue,
  PALETTE.green,
  PALETTE.amber,
  PALETTE.indigo,
  PALETTE.red,
  PALETTE.gray,
];

/** Album art, falling back to a lettered placeholder while unresolved. */
function Cover({
  coverId,
  alt,
  size,
  onClick,
}: {
  coverId: string | null;
  alt: string;
  size: "sm" | "lg";
  onClick?: (e: React.MouseEvent) => void;
}) {
  const [failed, setFailed] = useState(false);
  const cls = `cover cover-${size}${onClick ? " clickable" : ""}`;

  if (!coverId || failed) {
    return (
      <div
        className={`${cls} cover-empty`}
        onClick={onClick}
        aria-label={alt}
        title={alt}
      >
        <span>{alt.slice(0, 1).toUpperCase() || "?"}</span>
      </div>
    );
  }
  return (
    <img
      className={cls}
      src={api.music.coverUrl(coverId)}
      alt={alt}
      title={alt}
      loading="lazy"
      onError={() => setFailed(true)}
      onClick={onClick}
    />
  );
}

function NowSpinning({ now }: { now: NowPlaying | null }) {
  const lightbox = useLightbox();
  if (!now) {
    return (
      <Card title="Now spinning">
        <div className="muted">
          Nothing on the platter right now. Drop a needle and it will appear here.
        </div>
      </Card>
    );
  }

  const { play, session, track_number } = now;
  const album = session?.album ?? play.album;
  const label = album ?? play.title;

  return (
    <Card title="Now spinning">
      <div className="now-spinning">
        <Cover
          coverId={play.cover_id}
          alt={label ?? "Album"}
          size="lg"
          onClick={
            play.cover_id
              ? () => lightbox.open(api.music.coverUrl(play.cover_id!), label)
              : undefined
          }
        />
        <div className="now-meta">
          {album && <div className="now-album">{album}</div>}
          <div className="now-track">{play.title}</div>
          {play.artist && <div className="now-artist">{play.artist}</div>}
          <div className="now-sub">
            {[
              play.year,
              session
                ? `since ${timeOfDay(session.started_at)}`
                : `since ${timeOfDay(play.started_at)}`,
              session && session.track_count > 1
                ? `track ${track_number}`
                : null,
            ]
              .filter(Boolean)
              .join(" · ")}
          </div>
          {play.genre && <div className="now-genre">{play.genre}</div>}
        </div>
      </div>
    </Card>
  );
}

/** All-time odometer and personal bests. Never scoped to the range filter. */
function RecordsPanel({ records }: { records: MusicRecords }) {
  const longest = records.longest_session;
  const lightbox = useLightbox();
  if (records.spins === 0) return null;

  return (
    <Card
      title="All time"
      trailing={
        records.since && (
          <span className="muted small">since {calendarDate(records.since)}</span>
        )
      }
    >
      <div className="grid stats-grid">
        <Stat
          value={distance(records.stylus_metres)}
          label="Stylus travelled"
          tone="accent"
          hint={earthShare(records.earth_percent)}
        />
        <Stat
          value={longest ? duration(longest.duration_seconds) : "-"}
          label="Longest sitting"
        />
        <Stat value={records.spins} label="Albums spun" />
        <Stat
          value={hoursTotal(records.listening_seconds)}
          label="Time (approx)"
        />
      </div>

      {longest && (
        <div className="longest">
          <div className="longest-head">
            {calendarDate(longest.started_at)} · {timeOfDay(longest.started_at)}
            {" - "}
            {timeOfDay(longest.ended_at)} · {longest.album_count}{" "}
            {longest.album_count === 1 ? "album" : "albums"}
          </div>
          <div className="longest-covers">
            {longest.albums.map((a, i) => {
              const label = a.album ?? "Unknown";
              return (
                <Cover
                  key={`${a.album}|${i}`}
                  coverId={a.cover_id}
                  alt={label}
                  size="sm"
                  onClick={
                    a.cover_id
                      ? () =>
                          lightbox.open(
                            api.music.coverUrl(a.cover_id!),
                            `${label}${a.artist ? ` - ${a.artist}` : ""}`,
                          )
                      : undefined
                  }
                />
              );
            })}
          </div>
        </div>
      )}

      <div className="muted small stylus-note">
        Groove length for 12" records at 33⅓ rpm - about 430 m a side.
      </div>
    </Card>
  );
}

/** The collection list. Editing it re-groups the whole history retroactively,
    so it doubles as the correction mechanism for a misidentified spin. */
function ShelfPanel({ onSaved }: { onSaved: () => void }) {
  const toast = useToast();
  const [shelf, setShelf] = useState<ShelfPayload | null>(null);
  const [draft, setDraft] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    api.music
      .shelf()
      .then(setShelf)
      .catch(() => setShelf(null));
  }, []);

  if (!shelf) return null;
  const editing = draft !== null;

  const save = async () => {
    if (draft === null) return;
    setSaving(true);
    try {
      const saved = await api.music.saveShelf(draft);
      setShelf(saved);
      setDraft(null);
      toast.push(`Shelf saved - ${saved.records.length} records`, "success");
      onSaved();
    } catch (e) {
      toast.push(e instanceof Error ? e.message : String(e), "error");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card
      title={`Shelf (${shelf.records.length} records)`}
      trailing={
        editing ? (
          <div className="row">
            <Button onClick={() => setDraft(null)}>Cancel</Button>
            <Button variant="primary" onClick={save} busy={saving}>
              Save
            </Button>
          </div>
        ) : (
          <Button onClick={() => setDraft(shelf.text)}>Edit</Button>
        )
      }
    >
      {editing ? (
        <>
          <textarea
            className="shelf-editor"
            value={draft}
            spellCheck={false}
            onChange={(e) => setDraft(e.target.value)}
          />
          <div className="muted small">
            One record per line: <code>Artist - Album | alias</code>. Saving
            re-groups the whole history - nothing is baked into the stored plays.
          </div>
        </>
      ) : (
        <div className="shelf-list">
          {shelf.records.map((r) => (
            <div className="shelf-item" key={r.key}>
              <span className="shelf-album">{r.album}</span>
              {r.artist && <span className="shelf-artist">{r.artist}</span>}
            </div>
          ))}
        </div>
      )}
    </Card>
  );
}

function StatsPanel({ stats }: { stats: MusicStats }) {
  const artistSlices: Slice[] = stats.top_artists.slice(0, 6).map((a, i) => ({
    label: a.label,
    value: a.value,
    color: ARTIST_COLORS[i % ARTIST_COLORS.length],
  }));

  // A year of daily bars is unreadable; show the tail for the long ranges.
  const perDay = stats.per_day.slice(-Math.min(stats.per_day.length, 30));
  const lightbox = useLightbox();

  return (
    <>
      <Card title="Listening">
        <div className="grid stats-grid">
          <Stat value={stats.spins} label="Albums spun" tone="accent" />
          <Stat value={stats.unique_albums} label="Unique albums" />
          <Stat value={stats.unique_artists} label="Artists" />
          <Stat value={hoursTotal(stats.listening_seconds)} label="Time (approx)" />
        </div>
      </Card>

      <Card title={`Spins per day (last ${perDay.length}d)`}>
        {stats.spins === 0 ? (
          <div className="muted">No plays recorded in this range yet.</div>
        ) : (
          <BarChart
            data={perDay.map((d) => ({
              label: d.label.slice(5), // MM-DD
              value: d.value,
            }))}
            unit="spins"
            color={PALETTE.indigo}
            showValues={false}
          />
        )}
      </Card>

      {artistSlices.length > 0 && (
        <Card title="Top artists">
          <div className="row" style={{ alignItems: "center", gap: 20 }}>
            <Donut data={artistSlices} />
            <Legend
              items={artistSlices.map((s) => ({
                label: `${s.label} (${s.value})`,
                color: s.color,
              }))}
            />
          </div>
        </Card>
      )}

      {stats.top_albums.length > 0 && (
        <Card title="Most played records">
          <div className="album-grid">
            {stats.top_albums.map((a) => (
              <div className="album-tile" key={`${a.artist}|${a.album}`}>
                <Cover
                  coverId={a.cover_id}
                  alt={a.album}
                  size="sm"
                  onClick={
                    a.cover_id
                      ? () =>
                          lightbox.open(
                            api.music.coverUrl(a.cover_id!),
                            `${a.album}${a.artist ? ` - ${a.artist}` : ""}`,
                          )
                      : undefined
                  }
                />
                <div className="album-text">
                  <div className="album-name">{a.album}</div>
                  <div className="album-artist">{a.artist}</div>
                  <div className="album-sub">
                    {a.spins} {a.spins === 1 ? "spin" : "spins"} ·{" "}
                    {duration(a.seconds)}
                  </div>
                </div>
              </div>
            ))}
          </div>
        </Card>
      )}
    </>
  );
}

function SessionRow({ session }: { session: SessionEntry }) {
  const [open, setOpen] = useState(false);
  const lightbox = useLightbox();
  const label = session.album ?? session.tracks[0]?.title ?? "Unknown";

  return (
    <div className={`rec ${open ? "open" : ""}`}>
      <div className="rec-head" onClick={() => setOpen((v) => !v)}>
        <span className="rec-time">{timeOfDay(session.started_at)}</span>
        <Cover
          coverId={session.cover_id}
          alt={label}
          size="sm"
          onClick={
            session.cover_id
              ? (e) => {
                  // Don't also toggle the row open when enlarging the sleeve.
                  e.stopPropagation();
                  lightbox.open(api.music.coverUrl(session.cover_id!), label);
                }
              : undefined
          }
        />
        <div className="rec-text">
          <div className="rec-album">
            {session.album ?? session.tracks[0]?.title}
            {session.year && <span className="rec-year"> ({session.year})</span>}
            {session.from_shelf && (
              <span className="rec-shelf" title="Identified against your shelf">
                ●
              </span>
            )}
          </div>
          <div className="rec-artist">{session.artist ?? "Unknown artist"}</div>
        </div>
        <div className="rec-side">
          <span>
            {session.track_count}{" "}
            {session.track_count === 1 ? "track" : "tracks"}
          </span>
          <span className="muted">{duration(session.duration_seconds)}</span>
        </div>
        <span className="rec-caret">{open ? "-" : "+"}</span>
      </div>

      {open && (
        <ol className="rec-tracks">
          {session.tracks.map((t) => (
            <li key={t.id}>
              <span className="t-time">{timeOfDay(t.started_at)}</span>
              <span className="t-title">{t.title}</span>
              {t.artist !== session.artist && t.artist && !t.corrected_from && (
                <span className="t-artist">{t.artist}</span>
              )}
              {t.corrected_from && (
                <span
                  className="t-corrected"
                  title={`Shazam answered "${t.corrected_from}" - counted as part of this record`}
                >
                  {t.corrected_from}
                </span>
              )}
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}

function TrackRow({ play }: { play: Play }) {
  const label = play.album ?? play.title;
  return (
    <div className="rec">
      <div className="rec-head static">
        <span className="rec-time">{timeOfDay(play.started_at)}</span>
        <Cover coverId={play.cover_id} alt={label} size="sm" />
        <div className="rec-text">
          <div className="rec-album">{play.title}</div>
          <div className="rec-artist">
            {[play.artist, play.album].filter(Boolean).join(" · ") ||
              "Unknown artist"}
          </div>
        </div>
        <div className="rec-side">
          <span className="muted">{duration(play.duration_seconds)}</span>
        </div>
      </div>
    </div>
  );
}

/** Group timeline entries under local-day headings. */
function byDay<T>(items: T[], iso: (item: T) => string): [string, T[]][] {
  const groups: [string, T[]][] = [];
  let key: string | null = null;
  for (const item of items) {
    const k = dayKey(iso(item));
    if (k !== key) {
      groups.push([iso(item), []]);
      key = k;
    }
    groups[groups.length - 1][1].push(item);
  }
  return groups;
}

export function Music() {
  const [days, setDays] = useState(30);
  const [view, setView] = useState<"albums" | "tracks">("albums");
  const [now, setNow] = useState<NowPlaying | null>(null);
  const [stats, setStats] = useState<MusicStats | null>(null);
  const [records, setRecords] = useState<MusicRecords | null>(null);
  const [sessions, setSessions] = useState<SessionEntry[]>([]);
  const [plays, setPlays] = useState<Play[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [s, rec, sess, hist] = await Promise.all([
        api.music.stats(days),
        api.music.records(),
        api.music.sessions(days),
        api.music.history(days),
      ]);
      setStats(s);
      setRecords(rec);
      setSessions(sess);
      setPlays(hist);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, [days]);

  const loadNow = useCallback(async () => {
    try {
      setNow(await api.music.now());
    } catch {
      /* the live card is non-critical; keep the last known value */
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    loadNow();
    const id = window.setInterval(loadNow, NOW_POLL_MS);
    return () => window.clearInterval(id);
  }, [loadNow]);

  // Refresh the timeline when a new record starts, so it stays in step with
  // the live card without polling the whole history every 30s.
  const currentPlayId = now?.play.id ?? null;
  useEffect(() => {
    if (currentPlayId !== null) load();
  }, [currentPlayId, load]);

  const timeline = useMemo(
    () =>
      view === "albums"
        ? byDay(sessions, (s) => s.started_at)
        : byDay(plays, (p) => p.started_at),
    [view, sessions, plays],
  );

  const controls = (
    <div className="row">
      <Segmented value={days} options={RANGES} onChange={setDays} />
      <Button onClick={load} busy={loading}>
        Reload
      </Button>
    </div>
  );

  if (error) {
    return (
      <Card title="Listening history" trailing={controls}>
        <div className="callout danger">
          <span className="bar" />
          <div>{error}</div>
        </div>
      </Card>
    );
  }

  const empty = !loading && stats?.spins === 0;

  return (
    <div className="grid" style={{ gap: 16 }}>
      <NowSpinning now={now} />

      {/* Above the range control on purpose: everything below it is windowed,
          everything above it is not. An odometer that reset with the date
          filter would be no odometer at all. */}
      {records && <RecordsPanel records={records} />}

      <div className="section-title with-controls">
        <span>Listening history</span>
        {controls}
      </div>

      {empty ? (
        <Card>
          <div className="muted">
            Nothing recorded in this range yet. Plays are logged automatically
            whenever the turntable is running.
          </div>
        </Card>
      ) : (
        <>
          {stats && <StatsPanel stats={stats} />}

          <Card
            title="Timeline"
            trailing={<Segmented value={view} options={VIEWS} onChange={setView} />}
          >
            {timeline.length === 0 ? (
              <div className="muted">Nothing to show.</div>
            ) : (
              timeline.map(([iso, items]) => (
                <div className="day-group" key={iso}>
                  <div className="day-heading">
                    {dayHeading(iso)}
                    <span className="day-count">
                      {items.length} {view === "albums" ? "spins" : "tracks"}
                    </span>
                  </div>
                  {view === "albums"
                    ? (items as SessionEntry[]).map((s) => (
                        <SessionRow key={`${s.started_at}-${s.album}`} session={s} />
                      ))
                    : (items as Play[]).map((p) => (
                        <TrackRow key={p.id} play={p} />
                      ))}
                </div>
              ))
            )}
          </Card>
        </>
      )}

      <ShelfPanel onSaved={load} />

      {now && (
        <div className="meta">
          last recognized {relativeTime(now.play.ended_at)}
        </div>
      )}
    </div>
  );
}
