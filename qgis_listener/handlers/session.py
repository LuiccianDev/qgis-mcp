"""Handlers for the session: project checkpoints, and the journal as a script."""

import contextlib
import os
import tempfile
import time
from typing import ClassVar

from qgis.core import QgsFeatureRequest, QgsMessageLog, QgsProject, QgsVectorLayer, QgsWkbTypes

from ..compat import LAYER_VECTOR, MSG_INFO
from ..errors import CommandError
from ..limits import (
    CHECKPOINT_FEATURE_CHUNK_SIZE,
    LONG_LOOP_TIMEOUT,
    MAX_CHECKPOINT_MEMORY_FEATURES,
    MAX_CHECKPOINT_TOTAL_FEATURES,
)
from ..registry import command

# Runs in the QGIS Python console. Each call goes through the plugin's own
# dispatch, so a replay gets the same validation and output checks as the
# session it came from.
_SCRIPT_HEADER = '''\
"""Replay of a Luiccian QGIS MCP session, exported {created}.

Run it from the QGIS Python console (Plugins > Python Console > Show Editor,
open, Run) with the QGIS MCP plugin loaded and its server started. It stops at
the first command that fails.
"""

from qgis.core import QgsProject
from qgis.utils import plugins

_server = plugins["qgis_listener"].server
if _server is None:
    raise RuntimeError(
            "Start the Luiccian QGIS Listener server first "
"(Plugins > Luiccian QGIS Listener)"
        )

# Layer ids differ on every run: the id each layer had when the session was
# recorded, mapped onto the one it has in this run.
_ids = {{}}


def _swap(value):
    if isinstance(value, str):
        return _ids.get(value, value)
    if isinstance(value, list):
        return [_swap(v) for v in value]
    if isinstance(value, dict):
        return {{k: _swap(v) for k, v in value.items()}}
    return value


def mcp(command, _creates=(), **params):
    project = QgsProject.instance()
    before = set(project.mapLayers())
    response = _server._dispatch({{"type": command, "params": _swap(params)}})
    if response["status"] != "success":
        raise RuntimeError(f"{{command}}: {{response['message']}}")
    result = response["result"]
    if isinstance(result, dict) and result.get("executed") is False:
        raise RuntimeError(f"{{command}}: {{result.get('traceback') or result.get('error')}}")
    added = [project.mapLayer(i) for i in project.mapLayers() if i not in before]
    for old_id, name in _creates:
        match = next((lyr for lyr in added if lyr.name() == name), None)
        match = match or (added[0] if added else None)
        if match is not None:
            _ids[old_id] = match.id()
            added.remove(match)
    return result

'''


def _literal(value):
    """*value* as Python source; multi-line text as a raw block, as it was written."""
    if isinstance(value, str) and "\n" in value and "'''" not in value and value[-1] not in "\\'":
        return f"r'''{value}'''"
    return repr(value)


def _replay_line(entry):
    args = [repr(entry["command"])]
    args += [f"{name}={_literal(value)}" for name, value in entry["params"].items()]
    if entry["creates"]:
        args.append(f"_creates={entry['creates']!r}")
    return f"mcp({', '.join(args)})"


class SessionHandlers:
    """Checkpoints of the project, and the session journal exported as a script."""

    # Checkpoints kept; creating one more deletes the oldest.
    _MAX_CHECKPOINTS: ClassVar[int] = 20

    @staticmethod
    def _snapshot_memory_layer(layer, remaining_budget, deadline):
        """Copy *layer* features into a memory QgsVectorLayer in chunks, or return (None, 0)."""
        est_count = layer.featureCount()
        if (
            isinstance(est_count, int)
            and not isinstance(est_count, bool)
            and est_count > remaining_budget
        ):
            return None, 0

        geom_str = QgsWkbTypes.displayString(layer.wkbType())
        if not isinstance(geom_str, str) or not geom_str or geom_str == "Unknown":
            geom_str = "None"
        crs = layer.crs()
        crs_valid = bool(crs and crs.isValid())
        crs_authid = crs.authid() if crs_valid else ""
        has_authid = isinstance(crs_authid, str) and bool(crs_authid)
        uri = f"{geom_str}?crs={crs_authid}" if has_authid else geom_str
        snapshot = QgsVectorLayer(uri, layer.name(), "memory")
        if crs_valid and not has_authid:
            snapshot.setCrs(crs)

        provider = snapshot.dataProvider()
        fields = layer.fields()
        field_list = fields.toList() if hasattr(fields, "toList") else list(fields)
        if field_list:
            provider.addAttributes(field_list)
            snapshot.updateFields()

        batch = []
        copied = 0
        for feat in layer.getFeatures(QgsFeatureRequest()):
            deadline.check()
            if copied >= remaining_budget:
                return None, 0
            batch.append(feat)
            copied += 1
            if len(batch) >= CHECKPOINT_FEATURE_CHUNK_SIZE:
                provider.addFeatures(batch)
                batch = []
                deadline.check()
        if batch:
            provider.addFeatures(batch)
            deadline.check()
        snapshot.updateExtents()
        return snapshot, copied

    def _evict_checkpoints(self):
        """Evict oldest checkpoints when count or aggregate feature budget is exceeded."""
        total_features = sum(cp.get("memory_feature_count", 0) for cp in self._checkpoints.values())
        while len(self._checkpoints) > self._MAX_CHECKPOINTS or (
            len(self._checkpoints) > 1 and total_features > MAX_CHECKPOINT_TOTAL_FEATURES
        ):
            oldest = self._checkpoints.pop(next(iter(self._checkpoints)))
            total_features -= oldest.get("memory_feature_count", 0)
            with contextlib.suppress(OSError):
                os.remove(oldest["path"])

    @staticmethod
    def _restore_memory_features(provider, snapshot, deadline):
        """Reload snapshotted features into *provider* in chunks, checking *deadline*."""
        batch = []
        for feat in snapshot.getFeatures():
            deadline.check()
            batch.append(feat)
            if len(batch) >= CHECKPOINT_FEATURE_CHUNK_SIZE:
                provider.addFeatures(batch)
                batch = []
                deadline.check()
        if batch:
            provider.addFeatures(batch)
            deadline.check()

    def _snapshot_project_memory_layers(self, vectors, deadline):
        """Snapshot memory vector layers within the per-checkpoint feature budget."""
        memory = {}
        memory_feature_count = 0
        skipped_memory_layers = []
        for lyr in vectors:
            if lyr.providerType() != "memory":
                continue
            deadline.check()
            remaining = MAX_CHECKPOINT_MEMORY_FEATURES - memory_feature_count
            snapshot, copied = self._snapshot_memory_layer(lyr, remaining, deadline)
            if snapshot is None:
                skipped_memory_layers.append(lyr.name())
            else:
                memory[lyr.id()] = snapshot
                memory_feature_count += copied
        return memory, memory_feature_count, skipped_memory_layers

    @command
    def create_checkpoint(self, name=None, **kwargs):
        """Snapshot the project so restore_checkpoint can return to it.

        The project is written to a temporary .qgz, which holds everything a
        project file does: layers, styles, labels, layouts, themes, variables.
        Memory layers keep no features in a project file, so a copy of each is
        taken alongside (up to the per-checkpoint feature cap). Data in files
        and databases is not copied, and edits not yet committed are in neither.
        """
        project = QgsProject.instance()
        checkpoint_id = f"cp{next(self._checkpoint_ids)}"
        if self._checkpoint_dir is None:
            self._checkpoint_dir = tempfile.mkdtemp(prefix="qgis-mcp-checkpoints-")
        path = os.path.join(self._checkpoint_dir, f"{checkpoint_id}.qgz")

        deadline = self._make_deadline("create_checkpoint", timeout=LONG_LOOP_TIMEOUT)
        vectors = [lyr for lyr in project.mapLayers().values() if lyr.type() == LAYER_VECTOR]
        memory, memory_feature_count, skipped_memory_layers = self._snapshot_project_memory_layers(
            vectors, deadline
        )
        uncommitted = [
            lyr.name()
            for lyr in vectors
            if lyr.providerType() != "memory" and lyr.isEditable() and lyr.isModified()
        ]
        file_name, dirty = project.fileName(), project.isDirty()
        try:
            written = project.write(path)
        finally:
            # write(path) makes the temp file the project's own; the user's
            # project must stay where it was, saved or not.
            project.setFileName(file_name)
            project.setDirty(dirty)
        if not written:
            error = project.error()
            raise CommandError(f"Could not write the checkpoint{f': {error}' if error else ''}")

        checkpoint = {
            "id": checkpoint_id,
            "name": name or checkpoint_id,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "layer_count": len(project.mapLayers()),
            "path": path,
            "memory": memory,
            "memory_feature_count": memory_feature_count,
            # Journal position: commands after it are undone by a restore.
            "seq": self._journal[-1]["seq"] if self._journal else 0,
        }
        self._checkpoints[checkpoint_id] = checkpoint
        self._evict_checkpoints()
        QgsMessageLog.logMessage(f"Checkpoint {checkpoint_id} created", self.LOG_TAG, MSG_INFO)

        response = self._checkpoint_summary(checkpoint)
        notes = []
        if uncommitted:
            response["uncommitted_edits"] = uncommitted
            notes.append(
                "These layers have edits not yet committed, which the checkpoint does "
                "not hold. Commit them first to include them."
            )
        if skipped_memory_layers:
            response["skipped_memory_layers"] = skipped_memory_layers
            notes.append(
                f"Skipped memory layers exceeding the per-checkpoint limit of "
                f"{MAX_CHECKPOINT_MEMORY_FEATURES:,} features: "
                f"{', '.join(skipped_memory_layers)}. Their features will not be "
                "restored by restore_checkpoint."
            )
        if notes:
            response["note"] = " ".join(notes)
        return response

    @staticmethod
    def _checkpoint_summary(checkpoint):
        return {key: checkpoint[key] for key in ("id", "name", "created", "layer_count")}

    @command
    def list_checkpoints(self, **kwargs):
        checkpoints = [self._checkpoint_summary(cp) for cp in self._checkpoints.values()]
        return {"checkpoints": checkpoints, "count": len(checkpoints)}

    @command
    def restore_checkpoint(self, checkpoint_id, **kwargs):
        """Put the project back as it was at *checkpoint_id*.

        Everything the project holds is replaced, uncommitted edits included.
        The project keeps its own file name, and stays unsaved until the user
        saves it. The journal is rewound too, so export_session replays the
        restored state rather than the steps that were undone.
        """
        self._require_str(checkpoint_id, "checkpoint_id")
        checkpoint = self._checkpoints.get(checkpoint_id)
        if checkpoint is None:
            known = ", ".join(self._checkpoints) or "none"
            raise CommandError(f"No checkpoint {checkpoint_id!r}. Known checkpoints: {known}")
        canvas = self._canvas()
        project = QgsProject.instance()
        file_name = project.fileName()
        ok, unavailable = self._read_project(checkpoint["path"])
        if not ok:
            error = project.error()
            raise CommandError(f"Could not read the checkpoint{f': {error}' if error else ''}")
        project.setFileName(file_name)
        deadline = self._make_deadline("restore_checkpoint", timeout=LONG_LOOP_TIMEOUT)
        for layer_id, snapshot in checkpoint["memory"].items():
            deadline.check()
            layer = project.mapLayer(layer_id)
            if layer is None:
                continue
            provider = layer.dataProvider()
            provider.truncate()
            self._restore_memory_features(provider, snapshot, deadline)
            layer.updateExtents()
        project.setDirty(True)
        canvas.refresh()
        while self._journal and self._journal[-1]["seq"] > checkpoint["seq"]:
            evicted = self._journal.pop()
            self._journal_bytes = max(0, self._journal_bytes - evicted.get("bytes", 0))
        QgsMessageLog.logMessage(f"Checkpoint {checkpoint_id} restored", self.LOG_TAG, MSG_INFO)
        response = {"restored": checkpoint_id, **self._checkpoint_summary(checkpoint)}
        if unavailable:
            # Their sources went missing after the checkpoint (or before it).
            response["unavailable_layers"] = unavailable
        return response

    @command
    def export_session(self, path=None, clear=False, **kwargs):
        """The commands that changed something this session, as a PyQGIS script.

        Returns the script, or writes it to *path* and returns only the path.
        Every client connected to this QGIS shares one journal.
        """
        if path is not None:
            self._require_str(path, "path")
        entries = list(self._journal)
        script = _SCRIPT_HEADER.format(created=time.strftime("%Y-%m-%d %H:%M"))
        script += "".join(f"{_replay_line(entry)}\n" for entry in entries)
        response = {"command_count": len(entries)}
        if self._journal_truncated:
            response["truncated"] = True
            if self.MAX_JOURNAL_BYTES >= 1024 * 1024:
                size_cap = f"{self.MAX_JOURNAL_BYTES / (1024 * 1024):g} MiB"
            else:
                size_cap = f"{self.MAX_JOURNAL_BYTES} bytes"
            response["note"] = (
                f"The oldest commands were dropped: the journal keeps at most "
                f"{self.MAX_JOURNAL} commands and {size_cap}."
            )
        if path:
            try:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(script)
            except OSError as exc:
                raise CommandError(f"Failed to write session script to {path}: {exc}") from exc
            response["path"] = path
        else:
            response["script"] = script
        if clear:
            self._journal.clear()
            self._journal_bytes = 0
            self._journal_truncated = False
        return response
