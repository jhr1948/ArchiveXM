import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from database import Base, LocalTrack, Playlist, PlaylistTrack
from services import jukebox_trash as trash


class TrashRestoreTests(unittest.TestCase):
    def test_bulk_restore_with_gap_and_missing_entry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            engine = create_engine("sqlite://")
            Base.metadata.create_all(engine)
            with sessionmaker(bind=engine)() as db:
                playlist = Playlist(name="Test", track_count=4)
                db.add(playlist)
                db.flush()
                tracks = []
                for i in range(1, 5):
                    path = root / f"song{i}.m4a"
                    path.write_bytes(f"audio{i}".encode())
                    track = LocalTrack(file_path=str(path), filename=path.name, title=f"Song {i}")
                    db.add(track)
                    db.flush()
                    db.add(PlaylistTrack(playlist_id=playlist.id, track_id=track.id, position=i))
                    tracks.append(track)
                db.commit()
                with patch.object(trash, "backup_database"):
                    removed = trash.move_tracks(db, [tracks[1], tracks[3]], root)
                self.assertEqual(db.query(LocalTrack).count(), 2)
                self.assertEqual(len(trash.list_trash(root)), 2)
                keys = removed["trash_ids"]
                result = trash.restore_tracks(db, root, [keys[1], "missing", keys[0], keys[0]])
                self.assertEqual(len(result["restored"]), 2)
                self.assertEqual(len(result["failed"]), 1)
                self.assertEqual(db.query(LocalTrack).count(), 4)
                self.assertEqual(playlist.track_count, 4)
                order = db.query(LocalTrack.title).join(
                    PlaylistTrack, PlaylistTrack.track_id == LocalTrack.id
                ).order_by(PlaylistTrack.position).all()
                self.assertEqual([row[0] for row in order], ["Song 1", "Song 2", "Song 3", "Song 4"])
                self.assertEqual(trash.list_trash(root), [])
                for i in range(1, 5):
                    self.assertEqual((root / f"song{i}.m4a").read_bytes(), f"audio{i}".encode())
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
