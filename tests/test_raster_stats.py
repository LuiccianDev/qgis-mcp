"""Unit tests for bounded sampled raster statistics and minimal stat masks."""

from enum import IntFlag
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def _make_stats(lo=1.0, hi=99.0, mean=50.0, stdev=12.5):
    return SimpleNamespace(minimumValue=lo, maximumValue=hi, mean=mean, stdDev=stdev)


def _make_raster_layer(band_count=3):
    dp = MagicMock()
    dp.bandCount.return_value = band_count
    dp.sourceHasNoDataValue.return_value = True
    dp.sourceNoDataValue.return_value = -9999.0
    dp.useSourceNoDataValue.return_value = True
    dp.userNoDataValues.return_value = []
    dp.bandScale.return_value = 1.0
    dp.bandOffset.return_value = 0.0
    dp.dataType.return_value = 6

    extent = MagicMock()
    extent.xMinimum.return_value = 0.0
    extent.yMinimum.return_value = 0.0
    extent.xMaximum.return_value = 100.0
    extent.yMaximum.return_value = 100.0

    layer = MagicMock()
    layer.id.return_value = "raster_1"
    layer.width.return_value = 4096
    layer.height.return_value = 4096
    layer.bandCount.return_value = band_count
    layer.crs.return_value.authid.return_value = "EPSG:4326"
    layer.extent.return_value = extent
    layer.dataProvider.return_value = dp
    return layer, dp


def test_compat_band_statistics_defaults_to_bounded_sample(plugin_handlers):
    compat = plugin_handlers.layers  # ensure package loaded
    assert compat is not None
    import qgis_listener.compat as compat_mod

    provider = MagicMock()
    expected = _make_stats()
    provider.bandStatistics.return_value = expected

    result = compat_mod.band_statistics(provider, 2)

    assert result is expected
    assert compat_mod.DEFAULT_RASTER_STATS_SAMPLE_SIZE == 250_000
    args = provider.bandStatistics.call_args[0]
    assert args[0] == 2
    assert args[1] is compat_mod.RASTER_STATS_ALL
    assert args[3] == 250_000


def test_compat_band_statistics_passes_explicit_mask_and_sample_size(plugin_handlers):
    import qgis_listener.compat as compat_mod

    provider = MagicMock()
    compat_mod.band_statistics(provider, 1, stats=compat_mod.RASTER_STATS_MIN_MAX, sample_size=0)

    args = provider.bandStatistics.call_args[0]
    assert args[0] == 1
    assert args[1] is compat_mod.RASTER_STATS_MIN_MAX
    assert args[3] == 0


def test_compat_band_statistics_typeerror_fallback_casts_mask_to_int(plugin_handlers):
    import qgis_listener.compat as compat_mod

    class FlagLike:
        def __int__(self):
            return 0x18

    calls = []

    def fake_band_statistics(band, stats, extent, sample_size):
        calls.append((band, stats, sample_size))
        if not isinstance(stats, int):
            raise TypeError("expected int")
        return _make_stats()

    provider = MagicMock()
    provider.bandStatistics.side_effect = fake_band_statistics

    result = compat_mod.band_statistics(provider, 1, stats=FlagLike(), sample_size=250_000)

    assert result.minimumValue == 1.0
    assert len(calls) == 2
    assert isinstance(calls[1][1], int)
    assert calls[1] == (1, 0x18, 250_000)


def test_compat_enum_resolution_supports_qgis4_and_qgis328(plugin_handlers):
    import qgis_listener.compat as compat_mod

    class PyQt6RasterBandStatistic(IntFlag):
        Mean = 0x04
        StdDev = 0x08
        Min = 0x10
        Max = 0x20
        All = 0xFF

    qgis4_root = SimpleNamespace(RasterBandStatistic=PyQt6RasterBandStatistic)
    legacy_root = SimpleNamespace(Mean=0x04, StdDev=0x08, Min=0x10, Max=0x20, All=0xFF)
    empty_qgis = SimpleNamespace()

    # QGIS 4 / PyQt6 scoped IntFlag path
    min_q4 = compat_mod._enum((qgis4_root, "RasterBandStatistic.Min"), (legacy_root, "Min"))
    max_q4 = compat_mod._enum((qgis4_root, "RasterBandStatistic.Max"), (legacy_root, "Max"))
    mean_q4 = compat_mod._enum((qgis4_root, "RasterBandStatistic.Mean"), (legacy_root, "Mean"))
    stdev_q4 = compat_mod._enum((qgis4_root, "RasterBandStatistic.StdDev"), (legacy_root, "StdDev"))
    assert min_q4 is PyQt6RasterBandStatistic.Min
    assert compat_mod._combine_flags(min_q4, max_q4) == (
        PyQt6RasterBandStatistic.Min | PyQt6RasterBandStatistic.Max
    )
    assert compat_mod._combine_flags(min_q4, max_q4, mean_q4, stdev_q4) == (
        PyQt6RasterBandStatistic.Min
        | PyQt6RasterBandStatistic.Max
        | PyQt6RasterBandStatistic.Mean
        | PyQt6RasterBandStatistic.StdDev
    )

    # QGIS 3.28 unscoped fallback path
    min_q3 = compat_mod._enum((empty_qgis, "RasterBandStatistic.Min"), (legacy_root, "Min"))
    max_q3 = compat_mod._enum((empty_qgis, "RasterBandStatistic.Max"), (legacy_root, "Max"))
    assert min_q3 == 0x10
    assert compat_mod._combine_flags(min_q3, max_q3) == 0x30
    assert compat_mod._combine_flags(min_q3, None) is None


def test_get_raster_info_uses_bounded_basic_stats_by_default(plugin_handlers, monkeypatch):
    import qgis_listener.compat as compat_mod

    layer, dp = _make_raster_layer(band_count=2)
    recorded = []

    def spy_band_stats(provider, band, stats=None, sample_size=None):
        recorded.append((provider, band, stats, sample_size))
        return _make_stats(lo=band * 1.0, hi=band * 10.0, mean=band * 5.0, stdev=band * 2.0)

    monkeypatch.setattr(plugin_handlers.layers, "band_statistics", spy_band_stats)

    class Server(plugin_handlers.layers.LayerHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"

        def _get_raster_layer(self, layer_id):
            return layer

    result = Server().get_raster_info("raster_1")

    assert result["stats_approximate"] is True
    assert result["width"] == 4096
    assert result["height"] == 4096
    assert result["band_count"] == 2
    assert result["crs"] == "EPSG:4326"
    assert set(result["extent"]) == {"xmin", "ymin", "xmax", "ymax"}
    assert len(result["bands"]) == 2
    assert result["bands"][0]["min"] == 1.0
    assert result["bands"][0]["max"] == 10.0
    assert result["bands"][0]["mean"] == 5.0
    assert result["bands"][0]["stdev"] == 2.0
    assert result["bands"][0]["nodata"] == -9999.0
    assert result["bands"][0]["nodata_used"] is True

    assert len(recorded) == 2
    for idx, (prov, band, stats_mask, sample_size) in enumerate(recorded, start=1):
        assert prov is dp
        assert band == idx
        assert stats_mask is compat_mod.RASTER_STATS_BASIC
        assert stats_mask is not compat_mod.RASTER_STATS_ALL
        assert sample_size == 250_000


def test_get_raster_info_exact_stats_passes_sample_size_zero(plugin_handlers, monkeypatch):
    import qgis_listener.compat as compat_mod

    layer, _ = _make_raster_layer(band_count=2)
    recorded = []

    def spy_band_stats(provider, band, stats=None, sample_size=None):
        recorded.append((band, stats, sample_size))
        return _make_stats()

    monkeypatch.setattr(plugin_handlers.layers, "band_statistics", spy_band_stats)

    class Server(plugin_handlers.layers.LayerHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"

        def _get_raster_layer(self, layer_id):
            return layer

    result = Server().get_raster_info("raster_1", exact_stats=True)

    assert result["stats_approximate"] is False
    assert recorded == [
        (1, compat_mod.RASTER_STATS_BASIC, 0),
        (2, compat_mod.RASTER_STATS_BASIC, 0),
    ]


def test_style_band_range_uses_bounded_min_max_mask(plugin_handlers, monkeypatch):
    import qgis_listener.compat as compat_mod

    recorded = []

    def spy_band_stats(provider, band, stats=None, sample_size=None):
        recorded.append((band, stats, sample_size))
        return _make_stats(lo=5.0, hi=250.0)

    monkeypatch.setattr(plugin_handlers.style, "band_statistics", spy_band_stats)

    class Server(plugin_handlers.style.StyleHandlers, plugin_handlers.base.HandlerBase):
        pass

    server = Server()
    dp = MagicMock()

    # Default: bounded sample with Min | Max mask
    assert server._band_range(dp, 1, None, None) == (5.0, 250.0)
    assert recorded[-1] == (1, compat_mod.RASTER_STATS_MIN_MAX, 250_000)
    assert recorded[-1][1] is not compat_mod.RASTER_STATS_ALL

    # exact_stats=True: full resolution with Min | Max mask
    assert server._band_range(dp, 2, None, 100.0, exact_stats=True) == (5.0, 100.0)
    assert recorded[-1] == (2, compat_mod.RASTER_STATS_MIN_MAX, 0)

    # Explicit min and max: skips band_statistics completely
    before = len(recorded)
    assert server._band_range(dp, 1, 10.0, 20.0) == (10.0, 20.0)
    assert len(recorded) == before


@pytest.mark.parametrize(
    ("style_type", "expected_bands"),
    [
        ("singleband_pseudocolor", [1]),
        ("singleband_gray", [1]),
        ("multiband_color", [1, 2, 3]),
    ],
)
@pytest.mark.parametrize("exact_stats", [False, True])
def test_set_raster_style_passes_min_max_mask_and_sample_size(
    plugin_handlers, monkeypatch, style_type, expected_bands, exact_stats
):
    import qgis_listener.compat as compat_mod

    layer, _ = _make_raster_layer(band_count=3)
    recorded = []

    def spy_band_stats(provider, band, stats=None, sample_size=None):
        recorded.append((band, stats, sample_size))
        return _make_stats(lo=0.0, hi=255.0)

    monkeypatch.setattr(plugin_handlers.style, "band_statistics", spy_band_stats)

    class Server(plugin_handlers.style.StyleHandlers, plugin_handlers.base.HandlerBase):
        def _get_raster_layer(self, layer_id):
            return layer

        def _refresh_layer_symbology(self, lyr):
            pass

    result = Server().set_raster_style("raster_1", style_type, exact_stats=exact_stats)

    assert result["ok"] is True
    assert result["layer_id"] == "raster_1"
    assert result["applied"]["style_type"] == style_type
    expected_sample = 0 if exact_stats else 250_000
    assert recorded == [
        (b, compat_mod.RASTER_STATS_MIN_MAX, expected_sample) for b in expected_bands
    ]
