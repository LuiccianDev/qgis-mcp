"""Handlers for the project: load/save, CRS, variables, bookmarks, map themes."""

import html
import os
import re
from urllib.parse import unquote, urlsplit

from qgis.core import (
    QgsExpressionContextUtils,
    QgsMessageLog,
    QgsProject,
    QgsRectangle,
)

from ..compat import MSG_INFO
from ..errors import CommandError
from ..registry import command


def _project_error(project):
    """QGIS's reason for the last failed read/write, as a message suffix."""
    error = project.error()
    return f": {error}" if error else ""


def _validate_local_project_path(path):
    """Require a local filesystem path for projects, rejecting empty, control-char, UNC, and URI values."""
    if not isinstance(path, str) or not path.strip() or re.search(r"[\x00-\x1f]", path):
        raise CommandError("Project path must be a non-empty string")
    current = path
    for _ in range(6):
        if re.search(r"[\x00-\x1f]", current):
            raise CommandError("Project path must be a non-empty string")
        stripped = current.strip()
        normalized = stripped.replace("\\", "/")
        if normalized.startswith("//"):
            raise CommandError(
                "Project path must be a local file path, not a UNC path or remote URI"
            )
        parsed = urlsplit(normalized)
        # Single-letter schemes without netloc are Windows drive prefixes (e.g. C:\projects\map.qgz).
        if len(parsed.scheme) > 1 or parsed.netloc:
            raise CommandError(
                "Project path must be a local file path, not a UNC path or remote URI"
            )
        decoded = html.unescape(unquote(current))
        if decoded == current:
            break
        current = decoded


def _validate_new_project_path(path):
    """Ensure *path* is a valid local path with an existing writable parent directory."""
    _validate_local_project_path(path)
    if os.path.isdir(path):
        raise CommandError(f"Project path is a directory: {path}")
    parent = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(parent):
        raise CommandError(f"Parent directory does not exist: {parent}")
    if not os.access(parent, os.W_OK):
        raise CommandError(f"Parent directory is not writable: {parent}")


class ProjectHandlers:
    """The current project: files, CRS, variables, bookmarks, map themes."""

    @command
    def get_project_info(self, **kwargs):
        project = QgsProject.instance()

        info = {
            "filename": project.fileName(),
            "title": project.title(),
            "layer_count": len(project.mapLayers()),
            "crs": project.crs().authid(),
            "layers": [],
        }

        layers = list(project.mapLayers().values())
        preview = layers[:10]
        tree_map = self._layer_tree_map(project) if preview else {}
        for layer in preview:
            layer_info = {
                "id": layer.id(),
                "name": layer.name(),
                "type": self._get_layer_type(layer),
                "visible": layer.isValid()
                and self._is_visible(project, layer.id(), tree_map=tree_map),
            }
            info["layers"].append(layer_info)
        # Only the first 10 are listed; layer_count has the real total.
        info["layers_truncated"] = len(layers) > len(info["layers"])

        return info

    @command
    def save_project(self, path=None, **kwargs):
        if path is not None:
            _validate_local_project_path(path)
        project = QgsProject.instance()

        if path is None and not project.fileName():
            raise CommandError("No project path specified and no current project path")

        save_path = path if path is not None else project.fileName()
        _validate_local_project_path(save_path)
        if project.write(save_path):
            QgsMessageLog.logMessage(f"Project saved: {save_path}", self.LOG_TAG, MSG_INFO)
            return {"saved": save_path}
        else:
            raise CommandError(f"Failed to save project to {save_path}{_project_error(project)}")

    @command
    def load_project(self, path, **kwargs):
        _validate_local_project_path(path)
        project = QgsProject.instance()
        ok, unavailable = self._read_project(path)
        if ok:
            self._canvas().refresh()
            QgsMessageLog.logMessage(f"Project loaded: {path}", self.LOG_TAG, MSG_INFO)
            response = {"loaded": path, "layer_count": len(project.mapLayers())}
            if unavailable:
                response["unavailable_layers"] = unavailable
            return response
        else:
            raise CommandError(f"Failed to load project from {path}{_project_error(project)}")

    @command
    def create_new_project(self, path, **kwargs):
        _validate_new_project_path(path)
        iface = getattr(self, "iface", None)
        if iface is None:
            raise CommandError("QGIS interface is not available")
        canvas = self._canvas()
        # File > New, not project.clear(): clear() skips the defaults File > New
        # applies, leaving no CRS and ellipsoid NONE so every later measurement
        # was planimetric. It also only ran for a saved project, so an unsaved
        # one's layers carried over into the "empty" project.
        if not iface.newProject(False):
            raise CommandError("QGIS did not create a new project")
        project = QgsProject.instance()
        project.setFileName(path)
        canvas.refresh()
        if project.write():
            QgsMessageLog.logMessage(f"Project created: {path}", self.LOG_TAG, MSG_INFO)
            return {
                "created": f"Project created and saved successfully at: {path}",
                "layer_count": len(project.mapLayers()),
                "crs": project.crs().authid(),
                "ellipsoid": project.ellipsoid(),
            }
        else:
            raise CommandError(f"Failed to save project to {path}{_project_error(project)}")

    @command
    def get_project_variables(self, **kwargs):
        scope = QgsExpressionContextUtils.projectScope(QgsProject.instance())
        variables = {
            name: self._convert_attribute(scope.variable(name)) for name in scope.variableNames()
        }
        return {"variables": variables}

    @command
    def set_project_variable(self, key, value, **kwargs):
        QgsExpressionContextUtils.setProjectVariable(QgsProject.instance(), key, value)
        return {"ok": True, "key": key, "value": value}

    @command
    def set_project_crs(self, crs, **kwargs):
        """Set the project CRS."""
        new_crs = self._parse_crs(crs)
        QgsProject.instance().setCrs(new_crs)
        return {"ok": True, "crs": new_crs.authid(), "description": new_crs.description()}

    @command
    def get_bookmarks(self, **kwargs):
        """Get spatial bookmarks from the project."""
        bm = QgsProject.instance().bookmarkManager()
        bookmarks = []
        for b in bm.bookmarks():
            extent = b.extent()
            bookmarks.append(
                {
                    "id": b.id(),
                    "name": b.name(),
                    "group": b.group(),
                    "extent": {
                        "xmin": extent.xMinimum(),
                        "ymin": extent.yMinimum(),
                        "xmax": extent.xMaximum(),
                        "ymax": extent.yMaximum(),
                    },
                    "crs": extent.crs().authid() if extent.crs().isValid() else None,
                }
            )
        return {"bookmarks": bookmarks, "count": len(bookmarks)}

    @command
    def add_bookmark(self, name, xmin, ymin, xmax, ymax, crs=None, group="", **kwargs):
        """Add a spatial bookmark; the extent is in *crs*, else the project CRS."""
        from qgis.core import QgsBookmark, QgsReferencedRectangle

        # EPSG:4326 used to be assumed, so projected coordinates without a crs
        # made a bookmark off the globe. The project CRS is what every other
        # extent tool defaults to.
        xmin, ymin, xmax, ymax = self._parse_extent(
            xmin,
            ymin,
            xmax,
            ymax,
            allow_antimeridian=False,
            allow_degenerate=False,
            label="bookmark extent",
        )
        crs_obj = self._parse_crs(crs) if crs else QgsProject.instance().crs()
        extent = QgsReferencedRectangle(QgsRectangle(xmin, ymin, xmax, ymax), crs_obj)
        bookmark = QgsBookmark()
        bookmark.setName(name)
        bookmark.setGroup(group)
        bookmark.setExtent(extent)
        result = QgsProject.instance().bookmarkManager().addBookmark(bookmark)
        # addBookmark returns (id, success) tuple in QGIS 3.x+
        bookmark_id = result[0] if isinstance(result, (list, tuple)) else result
        if isinstance(result, (list, tuple)) and not result[1]:
            raise CommandError(f"QGIS did not add bookmark '{name}'")
        return {"ok": True, "id": bookmark_id, "name": name, "crs": crs_obj.authid()}

    @command
    def remove_bookmark(self, bookmark_id, **kwargs):
        """Remove a spatial bookmark by ID."""
        bm = QgsProject.instance().bookmarkManager()
        if not bm.removeBookmark(bookmark_id):
            raise CommandError(f"Bookmark not found: {bookmark_id}")
        return {"ok": True, "id": bookmark_id}

    @command
    def get_map_themes(self, **kwargs):
        """Get map themes (visibility presets)."""
        collection = QgsProject.instance().mapThemeCollection()
        themes = collection.mapThemes()
        result = []
        for name in themes:
            layer_ids = collection.mapThemeVisibleLayerIds(name)
            result.append(
                {
                    "name": name,
                    "visible_layer_count": len(layer_ids),
                    "visible_layer_ids": layer_ids,
                }
            )
        return {"themes": result, "count": len(result)}

    @command
    def add_map_theme(self, name, **kwargs):
        """Create a map theme from the current layer visibility state."""
        from qgis.core import QgsMapThemeCollection

        collection = QgsProject.instance().mapThemeCollection()
        root = QgsProject.instance().layerTreeRoot()
        model = self.iface.layerTreeView().layerTreeModel()
        record = QgsMapThemeCollection.createThemeFromCurrentState(root, model)
        if collection.hasMapTheme(name):
            collection.update(name, record)
            return {"ok": True, "name": name, "action": "updated"}
        else:
            collection.insert(name, record)
            return {"ok": True, "name": name, "action": "created"}

    @command
    def remove_map_theme(self, name, **kwargs):
        """Remove a map theme."""
        collection = QgsProject.instance().mapThemeCollection()
        if not collection.hasMapTheme(name):
            raise CommandError(f"Map theme not found: {name}")
        collection.removeMapTheme(name)
        return {"ok": True, "name": name}

    @command
    def apply_map_theme(self, name, **kwargs):
        """Apply a map theme (restore its layer visibility state)."""
        collection = QgsProject.instance().mapThemeCollection()
        if not collection.hasMapTheme(name):
            raise CommandError(f"Map theme not found: {name}")
        root = QgsProject.instance().layerTreeRoot()
        model = self.iface.layerTreeView().layerTreeModel()
        collection.applyTheme(name, root, model)
        self.iface.mapCanvas().refresh()
        return {"ok": True, "name": name}
