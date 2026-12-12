"""Where job files live: a local folder, or an Azure Blob Storage container.

Both backends expose the same small interface, keyed by "/"-separated names
such as "<job_id>/job.json". Nothing outside this module knows which is used.
"""

import mimetypes
import shutil
from pathlib import Path

from webapp import settings

CHUNK = 4 * 1024 * 1024


def guess_type(key):
    if key.endswith(".vtt"):
        return "text/vtt"
    return mimetypes.guess_type(key)[0] or "application/octet-stream"


class LocalStorage:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key):
        path = (self.root / key).resolve()
        if self.root.resolve() not in path.parents:
            raise ValueError(f"Invalid storage key: {key}")
        return path

    def put_file(self, key, local_path):
        dest = self._path(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        shutil.copyfile(local_path, tmp)
        tmp.replace(dest)

    def put_bytes(self, key, data):
        dest = self._path(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        tmp.write_bytes(data)
        tmp.replace(dest)

    def get_bytes(self, key):
        path = self._path(key)
        return path.read_bytes() if path.is_file() else None

    def download_to(self, key, local_path):
        shutil.copyfile(self._path(key), local_path)

    def size(self, key):
        path = self._path(key)
        return path.stat().st_size if path.is_file() else None

    def iter_range(self, key, start, length):
        with open(self._path(key), "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                data = f.read(min(CHUNK, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    def list_keys(self, suffix):
        return sorted(
            str(p.relative_to(self.root)).replace("\\", "/")
            for p in self.root.rglob("*" + suffix)
            if p.is_file()
        )

    def delete_prefix(self, prefix):
        target = self._path(prefix.rstrip("/"))
        if target.is_dir():
            shutil.rmtree(target)


class BlobStorage:
    """Azure Blob Storage. Signs in with the web app's managed identity
    (DefaultAzureCredential) unless a connection string is given (Azurite/local)."""

    def __init__(self, container):
        from azure.storage.blob import BlobServiceClient

        if settings.AZURE_STORAGE_CONNECTION_STRING:
            service = BlobServiceClient.from_connection_string(settings.AZURE_STORAGE_CONNECTION_STRING)
        else:
            from azure.identity import DefaultAzureCredential

            if not settings.AZURE_STORAGE_ACCOUNT_URL:
                raise RuntimeError("STORAGE_BACKEND=azure needs AZURE_STORAGE_ACCOUNT_URL")
            service = BlobServiceClient(
                settings.AZURE_STORAGE_ACCOUNT_URL,
                credential=DefaultAzureCredential(exclude_interactive_browser_credential=True),
            )
        self.container = service.get_container_client(container)
        if not self.container.exists():
            self.container.create_container()

    def _blob(self, key):
        return self.container.get_blob_client(key)

    def put_file(self, key, local_path):
        from azure.storage.blob import ContentSettings

        with open(local_path, "rb") as f:
            self._blob(key).upload_blob(
                f, overwrite=True, max_concurrency=2,
                content_settings=ContentSettings(content_type=guess_type(key)),
            )

    def put_bytes(self, key, data):
        from azure.storage.blob import ContentSettings

        self._blob(key).upload_blob(
            data, overwrite=True, content_settings=ContentSettings(content_type=guess_type(key))
        )

    def get_bytes(self, key):
        from azure.core.exceptions import ResourceNotFoundError

        try:
            return self._blob(key).download_blob().readall()
        except ResourceNotFoundError:
            return None

    def download_to(self, key, local_path):
        with open(local_path, "wb") as f:
            self._blob(key).download_blob(max_concurrency=2).readinto(f)

    def size(self, key):
        from azure.core.exceptions import ResourceNotFoundError

        try:
            return self._blob(key).get_blob_properties().size
        except ResourceNotFoundError:
            return None

    def iter_range(self, key, start, length):
        if length <= 0:
            return
        yield from self._blob(key).download_blob(offset=start, length=length).chunks()

    def list_keys(self, suffix):
        return sorted(b.name for b in self.container.list_blobs() if b.name.endswith(suffix))

    def delete_prefix(self, prefix):
        prefix = prefix.rstrip("/") + "/"
        for blob in self.container.list_blobs(name_starts_with=prefix):
            self.container.delete_blob(blob.name, delete_snapshots="include")


def create_storage():
    if settings.STORAGE_BACKEND == "azure":
        return BlobStorage(settings.STORAGE_CONTAINER)
    return LocalStorage(settings.DATA_DIR / settings.STORAGE_CONTAINER)
