"""Recoverable deletions. Audio and a metadata manifest survive DB rollback/crash."""
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from sqlalchemy import DateTime
from database import DATABASE_URL, LocalTrack, Playlist, PlaylistTrack


def backup_database():
    if not DATABASE_URL.startswith("sqlite:///"):
        raise ValueError("Safety backups require SQLite")
    source = Path(DATABASE_URL[len("sqlite:///"):]).resolve()
    root = source.parent / "backups"
    root.mkdir(parents=True, exist_ok=True)
    final = root / f"archivexm-before-delete-{datetime.utcnow():%Y%m%d-%H%M%S}-{uuid4().hex[:8]}.db"
    temporary = final.with_suffix(".tmp")
    try:
        src = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=30)
        dst = sqlite3.connect(temporary)
        try:
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise OSError("Backup integrity check failed")
        finally:
            dst.close()
            src.close()
        os.chmod(temporary, 0o600)
        with temporary.open("rb") as handle:
            os.fsync(handle.fileno())
        temporary.rename(final)
        sync_dir(root)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return final


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def trash_root(root):
    return Path(root).resolve() / ".archivexm" / "trash"


def source_path(value, root):
    root = Path(root).resolve()
    path = Path(value)
    # Production mounts the same library at /downloads and /app/downloads.
    for alias in (Path("/downloads"), Path("/app/downloads")):
        try:
            if alias.exists() and alias.samefile(root):
                path = root / path.relative_to(alias)
                break
        except (ValueError, OSError):
            pass
    if path.is_symlink():
        raise ValueError("Refusing to move a symbolic link")
    path = path.resolve()
    if not path.is_relative_to(root) or path.is_relative_to(trash_root(root)):
        raise ValueError("Audio path is outside the active library")
    return path


def snapshot(track):
    result = {}
    for col in LocalTrack.__table__.columns:
        value = getattr(track, col.name)
        result[col.name] = value.isoformat() if isinstance(value, datetime) else value
    return result


def recount(db, ids):
    db.flush()
    for pid in ids:
        playlist = db.get(Playlist, pid)
        if playlist:
            playlist.track_count = db.query(PlaylistTrack).filter_by(playlist_id=pid).count()


def move_tracks(db, tracks, root, move_files=True):
    backup_database()
    trash = trash_root(root)
    trash.mkdir(parents=True, exist_ok=True)
    sync_dir(trash.parent)
    prepared = []
    affected = set()
    ids = [track.id for track in tracks]
    try:
        for track in tracks:
            source = source_path(track.file_path, root)
            if move_files and not source.is_file():
                raise ValueError(f"Original audio missing: {track.title or track.filename}")
            memberships = []
            for row in db.query(PlaylistTrack).filter_by(track_id=track.id).all():
                playlist = db.get(Playlist, row.playlist_id)
                if playlist:
                    memberships.append({
                        "playlist_id": playlist.id, "playlist_name": playlist.name,
                        "created_at": playlist.created_at.isoformat() if playlist.created_at else None,
                        "position": row.position,
                    })
                    affected.add(playlist.id)
            key = uuid4().hex
            folder = trash / key
            folder.mkdir()
            sync_dir(trash)
            data = {
                "id": key, "deleted_at": datetime.utcnow().isoformat(),
                "track": snapshot(track), "memberships": memberships,
                "source": str(source), "audio_name": "audio" + source.suffix,
                "move_files": move_files,
            }
            with (folder / "manifest.json").open("x", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            sync_dir(folder)
            prepared.append((folder, data))
            if move_files:
                # Atomic same-filesystem rename. No destructive copy fallback.
                source.rename(folder / data["audio_name"])
                sync_dir(folder)
                sync_dir(source.parent)
            db.query(PlaylistTrack).filter_by(track_id=track.id).delete(synchronize_session=False)
            db.delete(track)
        recount(db, affected)
        db.commit()
    except Exception:
        db.rollback()
        for folder, data in reversed(prepared):
            audio = folder / data["audio_name"]
            source = Path(data["source"])
            try:
                if audio.is_file() and not source.exists():
                    os.link(audio, source)
                    sync_dir(source.parent)
                    audio.unlink()
                if not audio.exists():
                    (folder / "manifest.json").unlink(missing_ok=True)
                    folder.rmdir()
            except OSError as error:
                print(f"Retained recoverable trash entry {folder.name}: {error}")
        raise
    return {"success": True, "deleted": len(ids), "deleted_ids": ids,
            "affected_playlists": sorted(affected), "trash_ids": [d["id"] for _, d in prepared]}


def entries(root):
    trash = trash_root(root)
    if not trash.exists():
        return
    for folder in trash.iterdir():
        if not folder.is_dir() or folder.is_symlink():
            continue
        try:
            data = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
            if data["id"] == folder.name:
                yield folder, data
        except (OSError, ValueError, KeyError):
            continue


def list_trash(root):
    return sorted([
        {"id": data["id"], "title": data["track"].get("title"),
         "artist": data["track"].get("artist"), "filename": data["track"].get("filename"),
         "deleted_at": data["deleted_at"],
         "playlists": [m["playlist_name"] for m in data["memberships"]],
         "audio_available": (folder / data["audio_name"]).is_file() or Path(data["source"]).is_file()}
        for folder, data in entries(root)
    ], key=lambda row: row["deleted_at"], reverse=True)


def restore_track(db, root, key, *, entry=None):
    match = entry if entry is not None else next(((f, d) for f, d in entries(root) if d["id"] == key), None)
    if not match:
        raise FileNotFoundError("Trash entry not found")
    folder, data = match
    source = source_path(data["source"], root)
    audio = folder / data["audio_name"]
    track_data = dict(data["track"])
    old_path = track_data.pop("file_path")
    track_data.pop("id", None)
    if audio.is_file():
        source.parent.mkdir(parents=True, exist_ok=True)
        if source.exists():
            if not source.samefile(audio):
                raise FileExistsError("A different file exists at the original path; nothing overwritten")
        else:
            os.link(audio, source)
            sync_dir(source.parent)
    elif not source.is_file():
        raise FileNotFoundError("Recoverable audio is missing")
    try:
        track = db.query(LocalTrack).filter(LocalTrack.file_path.in_([old_path, str(source)])).first()
        if track is None:
            for column in LocalTrack.__table__.columns:
                value = track_data.get(column.name)
                if isinstance(column.type, DateTime) and value:
                    track_data[column.name] = datetime.fromisoformat(value)
            track = LocalTrack(file_path=old_path, **track_data)
            db.add(track)
            db.flush()
        affected, skipped = set(), []
        for member in data["memberships"]:
            playlist = db.get(Playlist, member["playlist_id"])
            created = playlist.created_at.isoformat() if playlist and playlist.created_at else None
            if not playlist or created != member["created_at"]:
                skipped.append(member["playlist_name"])
                continue
            affected.add(playlist.id)
            if db.query(PlaylistTrack).filter_by(playlist_id=playlist.id, track_id=track.id).first():
                continue
            pos = member["position"] if member["position"] is not None else 0
            # Deletion leaves original positions intact. Fill the gap instead
            # of shifting surviving songs unless that position is now occupied.
            if db.query(PlaylistTrack).filter_by(playlist_id=playlist.id, position=pos).first():
                db.query(PlaylistTrack).filter(
                    PlaylistTrack.playlist_id == playlist.id, PlaylistTrack.position >= pos
                ).update({PlaylistTrack.position: PlaylistTrack.position + 1}, synchronize_session=False)
            db.add(PlaylistTrack(playlist_id=playlist.id, track_id=track.id, position=pos))
        recount(db, affected)
        tid = track.id
        db.commit()
    except Exception:
        db.rollback()
        # Both hard links remain; retrying restore is safe.
        raise
    try:
        (folder / "manifest.json").unlink()
        audio.unlink(missing_ok=True)
        folder.rmdir()
        sync_dir(folder.parent)
    except OSError as error:
        print(f"Restore cleanup warning for {folder.name}: {error}")
    return {"success": True, "track_id": tid, "skipped_playlists": skipped}


def restore_tracks(db, root, keys):
    """Restore independently; one bad entry must not prevent the others."""
    available = {data["id"]: (folder, data) for folder, data in entries(root)}
    restored, failed = [], []
    for key in dict.fromkeys(keys):
        entry = available.get(key)
        if entry is None:
            failed.append({"id": key, "error": "Trash entry not found"})
            continue
        try:
            result = restore_track(db, root, key, entry=entry)
            restored.append({"id": key, **result})
        except Exception as error:
            db.rollback()
            print(f"Jukebox bulk restore failed for {key}: {error}")
            failed.append({"id": key, "error": str(error)[:300]})
    return {"restored": restored, "failed": failed}
