"""Handlers for layer symbology - vector renderers and raster renderers.

Both handlers are a table of renderer builders plus a common tail (apply the
renderer, repaint, refresh the legend).
"""

from typing import ClassVar

from qgis.core import (
    QgsCategorizedSymbolRenderer,
    QgsClassificationEqualInterval,
    QgsColorRampShader,
    QgsContrastEnhancement,
    QgsGraduatedSymbolRenderer,
    QgsHillshadeRenderer,
    QgsMultiBandColorRenderer,
    QgsRasterShader,
    QgsRectangle,
    QgsRendererCategory,
    QgsSingleBandGrayRenderer,
    QgsSingleBandPseudoColorRenderer,
    QgsSingleSymbolRenderer,
    QgsStyle,
    QgsSymbol,
)
from qgis.PyQt.QtGui import QColor

from ..compat import (
    CONTRAST_CLIP_MINMAX,
    CONTRAST_NONE,
    CONTRAST_STRETCH_CLIP_MINMAX,
    CONTRAST_STRETCH_MINMAX,
    DEFAULT_RASTER_STATS_SAMPLE_SIZE,
    GRAY_BLACK_TO_WHITE,
    GRAY_WHITE_TO_BLACK,
    RASTER_STATS_MIN_MAX,
    SHADER_CLASS_CONTINUOUS,
    SHADER_CLASS_EQUAL_INTERVAL,
    SHADER_CLASS_QUANTILE,
    SHADER_DISCRETE,
    SHADER_EXACT,
    SHADER_INTERPOLATED,
    band_statistics,
)
from ..errors import CommandError
from ..limits import (
    MAX_CATEGORIZED_SYMBOLS,
    MAX_STYLE_CLASSES,
    MIN_STYLE_CLASSES,
    _coerce_int,
    validate_int_range,
)
from ..registry import command
from ..wire import zip_strict


class StyleHandlers:
    """Vector and raster symbology."""

    @staticmethod
    def _color_ramp(name):
        """A named ramp from the default style, or raise.

        Falling back to another ramp while the response echoed the requested
        name misreported what was applied.
        """
        style = QgsStyle.defaultStyle()
        ramp = style.colorRamp(name)
        if ramp is None:
            raise CommandError(
                f"Unknown color ramp: {name!r}. Use one of {sorted(style.colorRampNames())}"
            )
        return ramp

    # style_type -> renderer builder. Each builder takes the layer and the
    # styling options and returns a renderer; applying it, repainting and
    # refreshing the legend is common to all three and stays in the handler.
    _VECTOR_STYLES: ClassVar[dict] = {
        "single": "_style_single",
        "categorized": "_style_categorized",
        "graduated": "_style_graduated",
    }

    @classmethod
    def _apply_symbol_overrides(cls, symbol, color=None, size=None):
        """Apply optional color and marker size / line width to a QgsSymbol."""
        if color is not None:
            qcolor = QColor(color)
            if not qcolor.isValid():
                raise CommandError(f"Invalid color: {color!r}")
            symbol.setColor(qcolor)
        if size is not None:
            size = cls._parse_finite_float(
                size, "size", min_value=0.0, max_value=500.0, strict_min=True
            )
            if hasattr(symbol, "setSize"):
                symbol.setSize(size)
            elif hasattr(symbol, "setWidth"):
                symbol.setWidth(size)

    @classmethod
    def _apply_renderer_overrides(cls, renderer, color=None, size=None):
        """Apply optional color (single symbol) and size/width to a renderer."""
        if hasattr(renderer, "symbol") and renderer.symbol() is not None:
            cls._apply_symbol_overrides(renderer.symbol(), color=color, size=size)
            return
        if hasattr(renderer, "sourceSymbol") and renderer.sourceSymbol() is not None:
            src = renderer.sourceSymbol().clone()
            cls._apply_symbol_overrides(src, size=size)
            renderer.setSourceSymbol(src)
        if hasattr(renderer, "categories"):
            for idx, cat in enumerate(renderer.categories()):
                sym = cat.symbol().clone()
                cls._apply_symbol_overrides(sym, size=size)
                renderer.updateCategorySymbol(idx, sym)

    @staticmethod
    def _default_symbol(layer):
        """Return the default symbol for *layer*, or raise if the layer has no geometry."""
        symbol = QgsSymbol.defaultSymbol(layer.geometryType())
        if symbol is None:
            raise CommandError(f"Layer '{layer.name()}' has no geometry and cannot be styled")
        return symbol

    @classmethod
    def _style_single(cls, layer, field, classes, color_ramp):
        return QgsSingleSymbolRenderer(cls._default_symbol(layer))

    @classmethod
    def _style_categorized(cls, layer, field, classes, color_ramp):
        idx = cls._field_index(layer, field, "categorized")
        cls._default_symbol(layer)
        raw_values = layer.uniqueValues(idx, MAX_CATEGORIZED_SYMBOLS + 1)
        if len(raw_values) > MAX_CATEGORIZED_SYMBOLS:
            raise CommandError(
                f"Field '{field}' has more than {MAX_CATEGORIZED_SYMBOLS} unique values; "
                "use graduated styling or filter the layer before categorized styling"
            )
        unique_values = sorted(raw_values, key=lambda x: str(x) if x is not None else "")
        ramp = cls._color_ramp(color_ramp)

        categories = []
        n = max(len(unique_values) - 1, 1)
        for i, value in enumerate(unique_values):
            symbol = cls._default_symbol(layer)
            symbol.setColor(ramp.color(i / n))
            label = str(value) if value is not None else "NULL"
            categories.append(QgsRendererCategory(value, symbol, label))
        return QgsCategorizedSymbolRenderer(field, categories)

    @classmethod
    def _style_graduated(cls, layer, field, classes, color_ramp):
        classes = validate_int_range(classes, "classes", MIN_STYLE_CLASSES, MAX_STYLE_CLASSES)
        cls._field_index(layer, field, "graduated")
        renderer = QgsGraduatedSymbolRenderer(field)
        renderer.setSourceSymbol(cls._default_symbol(layer).clone())
        renderer.setSourceColorRamp(cls._color_ramp(color_ramp))
        renderer.setClassificationMethod(QgsClassificationEqualInterval())
        renderer.updateClasses(layer, classes)
        return renderer

    @command
    def set_layer_style(
        self,
        layer_id,
        style_type,
        field=None,
        classes=5,
        color_ramp="Spectral",
        opacity=1.0,
        color=None,
        size=None,
        **kwargs,
    ):
        opacity = self._parse_finite_float(opacity, "opacity", min_value=0.0, max_value=1.0)
        layer = self._get_vector_layer(layer_id)
        builder = self._pick(self._VECTOR_STYLES, style_type, "style_type")
        renderer = getattr(self, builder)(layer, field, classes, color_ramp)
        if color is not None or size is not None:
            self._apply_renderer_overrides(renderer, color=color, size=size)
        layer.setRenderer(renderer)
        layer.setOpacity(opacity)

        self._refresh_layer_symbology(layer)
        return {"ok": True}

    _SHADER_INTERPOLATION: ClassVar[dict] = {
        "interpolated": SHADER_INTERPOLATED,
        "discrete": SHADER_DISCRETE,
        "exact": SHADER_EXACT,
    }

    _SHADER_CLASSIFICATION: ClassVar[dict] = {
        "continuous": SHADER_CLASS_CONTINUOUS,
        "equal_interval": SHADER_CLASS_EQUAL_INTERVAL,
        "quantile": SHADER_CLASS_QUANTILE,
    }

    _CONTRAST_ALGORITHMS: ClassVar[dict] = {
        "none": CONTRAST_NONE,
        "stretch": CONTRAST_STRETCH_MINMAX,
        "clip": CONTRAST_CLIP_MINMAX,
        "stretch_clip": CONTRAST_STRETCH_CLIP_MINMAX,
    }

    _GRAY_GRADIENTS: ClassVar[dict] = {
        "black_to_white": GRAY_BLACK_TO_WHITE,
        "white_to_black": GRAY_WHITE_TO_BLACK,
    }

    def _band_range(self, provider, band, min_value, max_value, exact_stats=False):
        """Resolve a band's min/max, falling back to its statistics."""
        lo = None if min_value is None else self._parse_finite_float(min_value, "min_value")
        hi = None if max_value is None else self._parse_finite_float(max_value, "max_value")
        if lo is not None and hi is not None:
            return lo, hi
        sample_size = 0 if exact_stats else DEFAULT_RASTER_STATS_SAMPLE_SIZE
        stats = band_statistics(provider, band, stats=RASTER_STATS_MIN_MAX, sample_size=sample_size)
        return (
            float(stats.minimumValue) if lo is None else lo,
            float(stats.maximumValue) if hi is None else hi,
        )

    # style_type -> renderer builder. Each takes the provider, a band-range
    # checker and the styling options, and returns (renderer, applied) - what
    # was actually used, which the response reports back. Applying the renderer
    # and refreshing is common to all four and stays in the handler.
    _RASTER_STYLES: ClassVar[dict] = {
        "singleband_pseudocolor": "_raster_pseudocolor",
        "singleband_gray": "_raster_gray",
        "multiband_color": "_raster_multiband",
        "hillshade": "_raster_hillshade",
    }

    def _contrast_enhancement(self, provider, band, lo, hi, contrast):
        """A configured contrast enhancement - gray and multiband both need one."""
        enhancement = QgsContrastEnhancement(provider.dataType(band))
        enhancement.setContrastEnhancementAlgorithm(
            self._pick(self._CONTRAST_ALGORITHMS, contrast, "contrast")
        )
        enhancement.setMinimumValue(lo)
        enhancement.setMaximumValue(hi)
        return enhancement

    def _raster_pseudocolor(self, provider, check_band, opts):
        classes = validate_int_range(
            opts["classes"], "classes", MIN_STYLE_CLASSES, MAX_STYLE_CLASSES
        )
        band = check_band(opts["band"], "band")
        lo, hi = self._band_range(
            provider, band, opts["min_value"], opts["max_value"], exact_stats=opts["exact_stats"]
        )
        shader_fn = QgsColorRampShader(
            lo,
            hi,
            self._color_ramp(opts["color_ramp"]),
            self._pick(self._SHADER_INTERPOLATION, opts["interpolation"], "interpolation"),
            self._pick(self._SHADER_CLASSIFICATION, opts["classification"], "classification"),
        )
        shader_fn.classifyColorRamp(classes, band, QgsRectangle(), provider)
        shader = QgsRasterShader()
        shader.setRasterShaderFunction(shader_fn)
        renderer = QgsSingleBandPseudoColorRenderer(provider, band, shader)
        applied = {
            "band": band,
            "min": lo,
            "max": hi,
            "color_ramp": opts["color_ramp"],
            "classes": classes,
        }
        return renderer, applied

    def _raster_gray(self, provider, check_band, opts):
        band = check_band(opts["band"], "band")
        lo, hi = self._band_range(
            provider, band, opts["min_value"], opts["max_value"], exact_stats=opts["exact_stats"]
        )
        renderer = QgsSingleBandGrayRenderer(provider, band)
        renderer.setGradient(self._pick(self._GRAY_GRADIENTS, opts["gradient"], "gradient"))
        renderer.setContrastEnhancement(
            self._contrast_enhancement(provider, band, lo, hi, opts["contrast"])
        )
        applied = {
            "band": band,
            "min": lo,
            "max": hi,
            "gradient": opts["gradient"],
            "contrast": opts["contrast"],
        }
        return renderer, applied

    def _raster_multiband(self, provider, check_band, opts):
        bands = [
            check_band(opts["red_band"], "red_band"),
            check_band(opts["green_band"], "green_band"),
            check_band(opts["blue_band"], "blue_band"),
        ]
        renderer = QgsMultiBandColorRenderer(provider, *bands)
        setters = (
            renderer.setRedContrastEnhancement,
            renderer.setGreenContrastEnhancement,
            renderer.setBlueContrastEnhancement,
        )
        ranges = []
        for setter, band in zip_strict(setters, bands):
            lo, hi = self._band_range(
                provider,
                band,
                opts["min_value"],
                opts["max_value"],
                exact_stats=opts["exact_stats"],
            )
            setter(self._contrast_enhancement(provider, band, lo, hi, opts["contrast"]))
            ranges.append({"band": band, "min": lo, "max": hi})
        return renderer, {"bands": ranges, "contrast": opts["contrast"]}

    def _raster_hillshade(self, provider, check_band, opts):
        band = check_band(opts["band"], "band")
        azimuth = self._parse_finite_float(opts["azimuth"], "azimuth")
        altitude = self._parse_finite_float(opts["altitude"], "altitude")
        z_factor = self._parse_finite_float(
            opts["z_factor"], "z_factor", min_value=0.0, strict_min=True
        )
        renderer = QgsHillshadeRenderer(provider, band, azimuth, altitude)
        renderer.setZFactor(z_factor)
        applied = {
            "band": band,
            "azimuth": azimuth,
            "altitude": altitude,
            "z_factor": z_factor,
        }
        return renderer, applied

    @command
    def set_raster_style(
        self,
        layer_id,
        style_type,
        band=1,
        color_ramp="Viridis",
        classes=5,
        min_value=None,
        max_value=None,
        classification="continuous",
        interpolation="interpolated",
        gradient="black_to_white",
        contrast="stretch",
        red_band=1,
        green_band=2,
        blue_band=3,
        azimuth=315.0,
        altitude=45.0,
        z_factor=1.0,
        exact_stats=False,
        **kwargs,
    ):
        layer = self._get_raster_layer(layer_id)
        provider = layer.dataProvider()
        band_count = provider.bandCount()

        def check_band(b, name):
            b = _coerce_int(b, name)
            if not 1 <= b <= band_count:
                raise CommandError(f"{name}={b} out of range (layer has {band_count} band(s))")
            return b

        # The options are a per-style-type union: only a subset means anything to
        # any one renderer, so they travel as a dict rather than 15 arguments
        # threaded through every builder.
        opts = {
            "band": band,
            "color_ramp": color_ramp,
            "classes": classes,
            "min_value": min_value,
            "max_value": max_value,
            "classification": classification,
            "interpolation": interpolation,
            "gradient": gradient,
            "contrast": contrast,
            "red_band": red_band,
            "green_band": green_band,
            "blue_band": blue_band,
            "azimuth": azimuth,
            "altitude": altitude,
            "z_factor": z_factor,
            "exact_stats": bool(exact_stats),
        }
        builder = self._pick(self._RASTER_STYLES, style_type, "style_type")
        renderer, used = getattr(self, builder)(provider, check_band, opts)

        layer.setRenderer(renderer)
        self._refresh_layer_symbology(layer)
        applied = {"style_type": style_type}
        applied.update(used)
        return {"ok": True, "layer_id": layer.id(), "applied": applied}
