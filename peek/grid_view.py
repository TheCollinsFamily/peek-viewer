import math
from pathlib import Path

from PySide6.QtCore import Qt, Signal, QUrl, QMimeData, QPoint, QTimer
from PySide6.QtGui import QPixmap, QImage, QPainter, QDragEnterEvent, QDropEvent, QMovie
from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QWidget, QLabel, QApplication, QSizePolicy, QFrame, QPushButton,
)
from PIL import Image

from peek import zipsource
from peek.utils import is_image, is_video, fit_size, get_media_files
from peek.resizable import ResizeMixin, bar_width
import logging
_log = logging.getLogger('rfab_viewer')

_GAP = 2
_DRAG_THRESHOLD = 12
_SIBLING_CACHE_SECS = 10

_REMOVE_BTN_STYLE = (
    "QPushButton { background: rgba(0,0,0,0.35); "
    "color: rgba(255,255,255,0.55); "
    "border: 1px solid rgba(255,255,255,0.15); border-radius: 4px; "
    "font-size: 14px; padding: 0; }"
    "QPushButton:hover { background: rgba(200,50,50,0.75); "
    "color: white; "
    "border-color: rgba(255,100,100,0.5); }"
)


def _movie_native_size(movie, file_path):
    """Native (w, h) of an animated GIF, for aspect-fit scaling."""
    from PySide6.QtGui import QImageReader
    sz = QImageReader(str(file_path)).size()
    if not sz.isValid() or sz.width() <= 0 or sz.height() <= 0:
        movie.jumpToFrame(0)
        sz = movie.currentImage().size()
    return (max(sz.width(), 1), max(sz.height(), 1))


def _get_aspect(fp):
    """Get width/height aspect ratio of a file."""
    if is_image(fp):
        try:
            img = Image.open(fp)
            w, h = img.size
            img.close()
            return w / max(h, 1)
        except Exception:
            return 1.0
    return 16 / 9


def _compute_rows(aspects, max_cols):
    """Partition images into rows of at most max_cols each, balancing counts
    across rows (5 images at 4 cols -> 3+2, not 4+1) so no row's cells end up
    wildly larger than the others."""
    n = len(aspects)
    if n == 0:
        return []
    max_cols = max(1, max_cols)
    num_rows = math.ceil(n / max_cols)
    base = n // num_rows
    extra = n % num_rows
    rows = []
    i = 0
    for r in range(num_rows):
        count = base + (1 if r < extra else 0)
        rows.append(list(range(i, i + count)))
        i += count
    return rows




class GridCell(QFrame):
    remove_requested = Signal(int)

    def __init__(self, index, file_path, aspect, parent=None):
        super().__init__(parent)
        self.index = index
        self.file_path = Path(file_path)
        self.aspect = aspect
        self.setStyleSheet("background-color: black;")
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._player = None
        self._audio = None

        _log.debug(f"CELL {index}: setting up media for {file_path}")
        if is_image(file_path):
            _log.debug(f"CELL {index}: calling _setup_image")
            self._setup_image()
        elif is_video(file_path):
            _log.debug(f"CELL {index}: calling _setup_video")
            self._setup_video()

        # Always-visible remove button (top-center)
        if is_video(file_path):
            # Video uses native surface — button must float above it
            self._remove_btn = QPushButton("\u2715")
            self._remove_btn.setWindowFlags(
                Qt.WindowType.FramelessWindowHint |
                Qt.WindowType.Tool |
                Qt.WindowType.WindowStaysOnTopHint
            )
            self._remove_btn.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            self._remove_btn.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            self._remove_btn_floating = True
        else:
            self._remove_btn = QPushButton("\u2715", self)
            self._remove_btn_floating = False
        self._remove_btn.setFixedSize(28, 28)
        self._remove_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._remove_btn.setStyleSheet(_REMOVE_BTN_STYLE)
        self._remove_btn.clicked.connect(self._on_remove)
        _log.debug(f"CELL {index}: created, floating={getattr(self, '_remove_btn_floating', False)}")

    def _on_remove(self):
        _log.info(f"CELL {self.index}: remove requested")
        self.remove_requested.emit(self.index)

    def _setup_image(self):
        _log.debug(f"CELL: _setup_image start for {self.file_path}")
        label = QLabel(self)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setStyleSheet("border: none;")
        label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._label = label
        self._movie = None

        # Animated GIF support
        if self.file_path.suffix.lower() == '.gif':
            _log.info(f"CELL GIF: detected .gif, trying QMovie for {self.file_path}")
            try:
                movie = QMovie(str(self.file_path))
                _log.info(f"CELL GIF: isValid={movie.isValid()} frameCount={movie.frameCount()}")
                if movie.isValid():
                    self._movie = movie
                    self._movie.setCacheMode(QMovie.CacheMode.CacheAll)
                    self._movie_size = _movie_native_size(movie, self.file_path)
                    # Frames are scaled here, never with setScaledSize: with
                    # CacheAll, QMovie keeps each frame at the size it was first
                    # decoded at, so after a resize every loop restart snapped
                    # back to the old size (Dec 14 2026).
                    self._pixmap = None
                    self._movie.frameChanged.connect(self._on_movie_frame)
                    self._movie.start()
                    _log.info(f"CELL GIF: movie started, state={self._movie.state()}")
                    return
            except Exception as e:
                _log.error(f"CELL GIF: exception {e}")

        try:
            pil_img = Image.open(self.file_path)
            pil_img = pil_img.convert("RGBA")
            data = pil_img.tobytes("raw", "RGBA")
            qimg = QImage(data, pil_img.width, pil_img.height, QImage.Format.Format_RGBA8888)
            self._pixmap = QPixmap.fromImage(qimg.copy())
        except Exception:
            self._pixmap = None
            label.setText("Error")
            label.setStyleSheet("color: #ff4444; border: none;")

    def _on_movie_frame(self, *_):
        movie = getattr(self, '_movie', None)
        if movie is None or not hasattr(self, '_label'):
            return
        frame = movie.currentPixmap()
        if frame.isNull():
            return
        w, h = self.width(), self.height()
        if w <= 0 or h <= 0:
            return
        fw, fh = fit_size(frame.width(), frame.height(), w, h)
        self._label.setPixmap(frame.scaled(fw, fh, Qt.AspectRatioMode.KeepAspectRatio,
                                           Qt.TransformationMode.SmoothTransformation))

    def _setup_video(self):
        _log.debug(f"CELL: _setup_video start for {self.file_path}")
        self._video_widget = QVideoWidget(self)
        self._video_widget.setStyleSheet("border: none;")
        self._video_widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        self._player = QMediaPlayer(self)
        self._audio = QAudioOutput(self)
        self._audio.setVolume(0.0)
        self._player.setAudioOutput(self._audio)
        self._player.setVideoOutput(self._video_widget)
        self._player.mediaStatusChanged.connect(self._on_status)

        url = QUrl.fromLocalFile(str(self.file_path.resolve()))
        self._player.setSource(url)
        self._player.play()

    def _on_status(self, status):
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._player.setPosition(0)
            self._player.play()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        w, h = self.width(), self.height()

        if hasattr(self, "_label"):
            self._label.setGeometry(0, 0, w, h)
            if getattr(self, '_movie', None):
                self._on_movie_frame()
            elif self._pixmap:
                # Fast scaling during active resize/drag, smooth otherwise.
                # Never skip: a skipped first render leaves the cell black.
                parent = self.parentWidget()
                resizing = (getattr(parent, '_resize_active', False)
                            or bool(QApplication.mouseButtons() & Qt.MouseButton.LeftButton))
                mode = (Qt.TransformationMode.FastTransformation if resizing
                        else Qt.TransformationMode.SmoothTransformation)
                fw, fh = fit_size(self._pixmap.width(), self._pixmap.height(), w, h)
                scaled = self._pixmap.scaled(fw, fh, Qt.AspectRatioMode.KeepAspectRatio, mode)
                self._label.setPixmap(scaled)

        if hasattr(self, "_video_widget"):
            self._video_widget.setGeometry(0, 0, w, h)

        # Position remove button top-right
        if hasattr(self, "_remove_btn"):
            self._remove_btn.move((w - 28) // 2, 4)
            self._remove_btn.raise_()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            parent = self.parentWidget()
            if parent and hasattr(parent, '_resize_mouse_press'):
                from peek.resizable import _detect_edge, _EDGE_NONE
                parent_pos = self.mapTo(parent, event.position().toPoint())
                edge = _detect_edge(parent, parent_pos)
                if edge != _EDGE_NONE or parent_pos.y() <= getattr(parent, '_DRAG_ZONE_HEIGHT', 50):
                    event.ignore()
                    return
            # Record for drag reorder (GridView reads this)
            if parent and hasattr(parent, '_start_cell_drag'):
                parent._start_cell_drag(self, event.globalPosition().toPoint())

    def mouseMoveEvent(self, event):
        parent = self.parentWidget()
        if parent and hasattr(parent, '_continue_cell_drag'):
            parent._continue_cell_drag(event.globalPosition().toPoint())

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            parent = self.parentWidget()
            was_dragging = getattr(parent, '_dragging', False) if parent else False
            if parent and hasattr(parent, '_end_cell_drag'):
                parent._end_cell_drag()
            # Set this cell as focused if it wasn't a drag
            if not was_dragging and parent and hasattr(parent, '_set_focused_cell'):
                parent._set_focused_cell(self.index)
                parent.setFocus()

    def mouseDoubleClickEvent(self, event):
        parent = self.parentWidget()
        if parent and hasattr(parent, '_toggle_fullscreen'):
            parent._toggle_fullscreen()
        event.accept()

    def cleanup(self):
        if getattr(self, '_remove_btn_floating', False) and hasattr(self, '_remove_btn'):
            self._remove_btn.close()
        if self._player:
            self._player.stop()
        if getattr(self, '_movie', None):
            self._movie.stop()
            try:
                self._movie.frameChanged.disconnect(self._on_movie_frame)
            except (RuntimeError, TypeError):
                pass


class GridView(ResizeMixin, QWidget):
    cell_clicked = Signal(int, str)
    closed = Signal()

    def __init__(self, file_paths, max_columns=4, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Window
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setStyleSheet("background-color: #0a0a0a;")
        self.setMinimumSize(400, 300)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self.file_paths = [Path(p) for p in file_paths]
        self._cells = []
        _log.debug(f"GRID: creating {len(file_paths)} cells")
        self._is_fullscreen = False
        self._max_columns = max_columns

        # Drag reorder state
        self._drag_cell = None
        # Debounced smooth re-render after resize settles (cells render fast
        # during the drag; this restores full quality shortly afterwards)
        self._smooth_timer = QTimer(self)
        self._smooth_timer.setSingleShot(True)
        self._smooth_timer.setInterval(150)
        self._smooth_timer.timeout.connect(self._finalize_resize)
        self._drag_start_pos = None
        self._dragging = False

        self._resize_active = False
        self._layout_mode = 'auto'  # 'auto', '1row', '2row'
        self._focused_cell_idx = None  # last clicked/interacted cell for navigation
        self._sibling_cache = {}  # directory -> (scan time, sorted media files)
        self._resize_init()
        self.setAcceptDrops(True)

        # Read aspect ratios and create cells
        self._aspects = [_get_aspect(fp) for fp in self.file_paths]
        for i, fp in enumerate(self.file_paths):
            cell = GridCell(i, fp, self._aspects[i], self)
            cell.remove_requested.connect(self._remove_cell)
            self._cells.append(cell)

        # Choose initial window size to fit content with no wasted space
        screen = QApplication.primaryScreen().availableGeometry()
        max_w = int(screen.width() * 0.92)
        max_h = int(screen.height() * 0.92)

        rows = _compute_rows(self._aspects, max_columns)
        # h_ratio = total_height / content_width for justified layout
        total_h_ratio = 0.0
        for row_indices in rows:
            row_aspect_sum = sum(self._aspects[i] for i in row_indices)
            total_h_ratio += 1.0 / max(row_aspect_sum, 0.1)
        # Add gap contribution
        gap_h = _GAP * (len(rows) + 1)

        # Try fitting to width first
        win_w = max_w
        win_h = int(win_w * total_h_ratio + gap_h)
        if win_h > max_h:
            # Too tall, fit to height instead
            win_h = max_h
            win_w = int((win_h - gap_h) / max(total_h_ratio, 0.01))
        win_w = max(400, min(win_w, max_w))
        win_h = max(300, min(win_h, max_h))

        self.resize(win_w, win_h)
        self._center_on_screen()
        self._create_fullscreen_btn()
        self._add_layout_buttons()
        self._do_layout()
        # Hide remove button when only one cell (window X suffices)
        if len(self._cells) == 1:
            self._cells[0]._remove_btn.hide()
        # Default focused cell to last cell
        if self._cells:
            self._focused_cell_idx = len(self._cells) - 1
        self.setFocus()

    def _do_layout(self):
        """Position cells using justified row layout -- images fill space perfectly."""
        _log.debug(f"_do_layout: w={self.width()} h={self.height()} cells={len(self._cells)}")
        w = self.width()
        h = self.height()
        if w <= 0 or h <= 0 or not self._cells:
            return

        content_w = w - _GAP * 2
        if content_w <= 0:
            return

        n = len(self._aspects)
        if self._layout_mode == '1row':
            use_cols = n
        elif self._layout_mode == '2row':
            use_cols = max(1, math.ceil(n / 2))
        else:
            # Auto mode: find best column count by scoring
            use_cols = 1
            use_score = float('inf')
            for tc in range(1, min(n, self._max_columns) + 1):
                tr = _compute_rows(self._aspects, tc)
                tg = _GAP * (len(tr) + 1)
                nh = tg
                for ri in tr:
                    nh += content_w / max(sum(self._aspects[k] for k in ri), 0.1)
                sc = h / max(nh, 1)
                s = abs(math.log(max(sc, 0.01)))
                if s < use_score:
                    use_score = s
                    use_cols = tc

        rows = _compute_rows(self._aspects, use_cols)

        row_natural_heights = []
        for row_indices in rows:
            row_aspect_sum = sum(self._aspects[i] for i in row_indices)
            row_natural_heights.append(content_w / max(row_aspect_sum, 0.1))

        total_gaps = _GAP * (len(rows) + 1)
        available_h = h - total_gaps
        natural_sum = sum(row_natural_heights)
        scale = available_h / max(natural_sum, 1)

        y = _GAP
        for row_idx, row_indices in enumerate(rows):
            row_h = max(1, int(row_natural_heights[row_idx] * scale))
            row_aspect_sum = sum(self._aspects[i] for i in row_indices)
            x = _GAP
            for j, cell_idx in enumerate(row_indices):
                frac = self._aspects[cell_idx] / max(row_aspect_sum, 0.1)
                cell_w = int(frac * content_w)
                # Last cell in row gets remaining width (avoid rounding gaps)
                if j == len(row_indices) - 1:
                    cell_w = w - _GAP - x
                self._cells[cell_idx].setGeometry(x, y, max(cell_w, 1), row_h)
                self._cells[cell_idx].show()
                x += cell_w + _GAP
            y += row_h + _GAP
        self._raise_grab_handle()
        _log.debug(f"GRID INIT: {len(self._cells)} cells created")
        # Hide remove buttons that conflict with the top button bar (top-right area)
        _BAR_H = 48
        if len(self._cells) > 1:
            bar_w = bar_width(self._wc_buttons) if hasattr(self, '_wc_buttons') else 180
            bar_left = w - bar_w
            for cell in self._cells:
                if hasattr(cell, '_remove_btn'):
                    # X button is at center-top of cell
                    btn_center_x = cell.x() + cell.width() // 2
                    if cell.y() < _BAR_H and btn_center_x > bar_left - 14:
                        cell._remove_btn.hide()
                    else:
                        cell._remove_btn.show()
        # Delay floating button show to after window is on screen
        from PySide6.QtCore import QTimer
        QTimer.singleShot(100, self._show_floating_remove_btns)

    def _center_on_screen(self):
        screen = QApplication.primaryScreen().availableGeometry()
        x = (screen.width() - self.width()) // 2 + screen.x()
        y = (screen.height() - self.height()) // 2 + screen.y()
        self.move(x, y)

    def _on_cell_clicked(self, index):
        if 0 <= index < len(self.file_paths):
            self.cell_clicked.emit(index, str(self.file_paths[index]))

    def _remove_cell(self, index):
        """Remove a file from the grid by cell index."""
        if index < 0 or index >= len(self._cells):
            return
        if len(self._cells) <= 1:
            self.close()
            return
        cell = self._cells[index]
        cell.cleanup()
        cell.hide()
        cell.deleteLater()
        del self._cells[index]
        del self.file_paths[index]
        del self._aspects[index]
        for i, c in enumerate(self._cells):
            c.index = i
        # Hide remove button when only one cell remains (window X suffices)
        if len(self._cells) == 1:
            self._cells[0]._remove_btn.hide()
        self._do_layout()

    # -- Drag reorder (called by GridCell mouse handlers) --
    def _start_cell_drag(self, cell, global_pos):
        self._drag_cell = cell
        self._drag_start_pos = global_pos
        self._dragging = False

    def _continue_cell_drag(self, global_pos):
        if not self._drag_cell or not self._drag_start_pos:
            return
        dist = (global_pos - self._drag_start_pos).manhattanLength()
        if dist >= _DRAG_THRESHOLD:
            self._dragging = True
            pos = self.mapFromGlobal(global_pos)
            self._update_drag_reorder(pos)

    def _end_cell_drag(self):
        self._drag_cell = None
        self._drag_start_pos = None
        self._dragging = False

    def _update_drag_reorder(self, pos):
        """During drag, insert the dragged cell at the drop position (shift, not swap)."""
        if not self._drag_cell or self._drag_cell not in self._cells:
            return
        src = self._drag_cell.index
        for cell in self._cells:
            if cell is not self._drag_cell and cell.geometry().contains(pos):
                dst = cell.index
                if src == dst:
                    break
                # Remove from old position and insert at new position
                cell_obj = self._cells.pop(src)
                fp_obj = self.file_paths.pop(src)
                asp_obj = self._aspects.pop(src)
                self._cells.insert(dst, cell_obj)
                self.file_paths.insert(dst, fp_obj)
                self._aspects.insert(dst, asp_obj)
                # Re-index all cells
                for i, c in enumerate(self._cells):
                    c.index = i
                self._do_layout()
                break

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._reposition_fs_btn()
        self._do_layout()
        self._smooth_timer.start()

    def _show_floating_remove_btns(self):
        """Position and show floating remove buttons for video cells."""
        if not self.isVisible() or len(self._cells) <= 1:
            return
        _log.debug(f"FLOAT BTNS: showing for {len(self._cells)} cells")
        bar_w = bar_width(self._wc_buttons) if hasattr(self, '_wc_buttons') else 180
        bar_left = self.width() - bar_w
        for c in self._cells:
            if getattr(c, "_remove_btn_floating", False):
                try:
                    # Skip if cell X button overlaps button bar (top-right)
                    btn_center_x = c.x() + c.width() // 2
                    if c.y() < 48 and btn_center_x > bar_left - 14:
                        c._remove_btn.hide()
                        continue
                    w = c.width()
                    gp = c.mapToGlobal(c.rect().topLeft())
                    c._remove_btn.move(gp.x() + (w - 28) // 2, gp.y() + 4)
                    if c._remove_btn.isHidden():
                        c._remove_btn.show()
                except RuntimeError:
                    pass

    def moveEvent(self, event):
        super().moveEvent(event)
        _log.debug(f"GRID MOVE: pos={self.pos().x()},{self.pos().y()}")
        # Reposition floating remove buttons on video cells
        for cell in self._cells:
            if getattr(cell, '_remove_btn_floating', False) and hasattr(cell, '_remove_btn'):
                w = cell.width()
                gp = cell.mapToGlobal(cell.rect().topLeft())
                cell._remove_btn.move(gp.x() + (w - 28) // 2, gp.y() + 4)

    def hideEvent(self, event):
        super().hideEvent(event)
        for cell in self._cells:
            if getattr(cell, '_remove_btn_floating', False) and hasattr(cell, '_remove_btn'):
                cell._remove_btn.hide()

    def showEvent(self, event):
        super().showEvent(event)
        if len(self._cells) > 1:
            for cell in self._cells:
                if getattr(cell, '_remove_btn_floating', False) and hasattr(cell, '_remove_btn'):
                    cell._remove_btn.show()
        if self._btn_bar:
            QTimer.singleShot(200, self._safe_reshow_btn_bar)

    def mousePressEvent(self, event):
        started = self._resize_mouse_press(event)
        if started:
            # Native system move/resize never delivers a mouseReleaseEvent,
            # so only manual (tracked) drags may hold _resize_active.
            self._resize_active = (started == 'manual')
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._resize_mouse_move(event):
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        was_resizing = self._resize_active
        self._resize_active = False
        self._resize_mouse_release(event)
        if was_resizing:
            self._finalize_resize()

    def _finalize_resize(self):
        """Force one final smooth-quality render after resize completes."""
        for cell in self._cells:
            if hasattr(cell, '_label') and hasattr(cell, '_pixmap') and cell._pixmap:
                w, h = cell.width(), cell.height()
                fw, fh = fit_size(cell._pixmap.width(), cell._pixmap.height(), w, h)
                scaled = cell._pixmap.scaled(fw, fh, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
                cell._label.setPixmap(scaled)

    def keyPressEvent(self, event):
        key = event.key()
        mods = event.modifiers()
        _log.info(f"GRID KEY: {key}")
        if key == Qt.Key.Key_Escape:
            if self._is_fullscreen:
                self._toggle_fullscreen()
            else:
                self.close()
        elif key == Qt.Key.Key_F:
            self._toggle_fullscreen()
        elif key == Qt.Key.Key_Left:
            if mods & Qt.KeyboardModifier.ControlModifier:
                self._max_columns = max(1, self._max_columns - 1)
                _log.info(f"GRID KEY CTRL+LEFT: max_columns now {self._max_columns}")
                self._do_layout()
            else:
                self._navigate_focused(-1)
        elif key == Qt.Key.Key_Right:
            if mods & Qt.KeyboardModifier.ControlModifier:
                self._max_columns = min(len(self._cells), self._max_columns + 1)
                _log.info(f"GRID KEY CTRL+RIGHT: max_columns now {self._max_columns}")
                self._do_layout()
            else:
                self._navigate_focused(1)
        else:
            super().keyPressEvent(event)

    def mouseDoubleClickEvent(self, event):
        self._toggle_fullscreen()
        event.accept()

    def _toggle_fullscreen(self):
        if self._is_fullscreen:
            _log.info("FULLSCREEN: off")
            self.showNormal()
            self._is_fullscreen = False
        else:
            _log.info("FULLSCREEN: on")
            self.showFullScreen()
            self._is_fullscreen = True

    def _add_layout_buttons(self):
        """Add layout mode buttons (auto grid / 1 row / 2 rows) to the button bar.

        Drawn icons (little boxes), not text glyphs: the one-row button used to be a heavy
        horizontal line, the same shape as the minimize button's em dash further along the
        bar, and the wrong one minimized the window. The group also sits a gap apart from
        the window controls (see bar_width / reposition in resizable.py)."""
        from peek.resizable import _WC_BTN_STYLE, make_grid_icon, log_clicks, _ICON_PX
        from PySide6.QtCore import QSize
        if not self._btn_bar:
            return

        def layout_button(rows, cols, tip, name, handler):
            btn = QPushButton("", self._btn_bar)
            btn.setIcon(make_grid_icon(rows, cols))
            btn.setIconSize(QSize(_ICON_PX, _ICON_PX))
            btn.setFixedSize(28, 28)
            btn.setStyleSheet(_WC_BTN_STYLE)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(tip)
            btn.setProperty('layout_group', True)
            log_clicks(btn, name)
            btn.clicked.connect(handler)
            btn.show()
            return btn

        auto_btn = layout_button(2, 2, "Auto grid", "layout auto", self._set_layout_auto)
        row1_btn = layout_button(1, 3, "Everything in one row", "layout 1row", self._set_layout_1row)
        row2_btn = layout_button(2, 3, "Two rows", "layout 2row", self._set_layout_2row)
        # No minimize button on the grid's bar (Nov 6 2026). Even after the Oct 30 redraw,
        # Collins kept hitting it when he meant "everything in one row": the log of Nov 2 and
        # Nov 4 shows a grid of 4-5 pages built, then BTN: minimize (twice each time), and not
        # one "BTN: layout 1row" since the fix. A short bar still reads as "a line". The grid
        # is a viewing surface he never minimizes on purpose; the taskbar button and Win+Down
        # still minimize it. Single-image viewers keep their minimize button.
        mb = getattr(self, '_minimize_btn', None)
        if mb is not None and mb in self._wc_buttons:
            self._wc_buttons.remove(mb)
            mb.hide()
            mb.deleteLater()
            self._minimize_btn = None
        self._wc_buttons.insert(0, auto_btn)
        self._wc_buttons.insert(1, row1_btn)
        self._wc_buttons.insert(2, row2_btn)

        self._btn_bar.reposition()

    def _set_layout_auto(self):
        self._layout_mode = 'auto'
        self._max_columns = 4
        _log.info(f"LAYOUT: auto, {len(self._cells)} cells")
        self._do_layout()

    def _set_layout_1row(self):
        self._layout_mode = '1row'
        self._max_columns = len(self._cells)
        _log.info(f"LAYOUT: one row, {len(self._cells)} cells")
        self._do_layout()

    def _set_layout_2row(self):
        self._layout_mode = '2row'
        import math
        self._max_columns = max(1, math.ceil(len(self._cells) / 2))
        _log.info(f"LAYOUT: two rows, {len(self._cells)} cells")
        self._do_layout()

    def _set_focused_cell(self, index):
        """Set the focused cell and update visual indicator."""
        if index < 0 or index >= len(self._cells):
            return
        old_idx = self._focused_cell_idx
        self._focused_cell_idx = index
        # Remove highlight from old focused cell
        if old_idx is not None and 0 <= old_idx < len(self._cells):
            self._cells[old_idx].setStyleSheet("background-color: black;")
        # Highlight new focused cell
        self._cells[index].setStyleSheet(
            "background-color: black; border: 1px solid rgba(88, 166, 255, 0.5);"
        )

    def _siblings_for(self, parent_dir):
        """Sorted media files of a directory, reused for a few seconds so a run
        of arrow-key presses scans the folder once instead of once per press."""
        import time
        key = str(parent_dir)
        now = time.monotonic()
        cached = self._sibling_cache.get(key)
        if cached and now - cached[0] < _SIBLING_CACHE_SECS:
            return cached[1]
        siblings = get_media_files(parent_dir)
        if siblings:
            self._sibling_cache[key] = (now, siblings)
        return siblings

    def _navigate_focused(self, delta):
        """Navigate the focused cell to the next/prev file in its directory."""
        if not self._cells:
            return
        idx = self._focused_cell_idx
        if idx is None or idx < 0 or idx >= len(self._cells):
            idx = len(self._cells) - 1
            self._focused_cell_idx = idx

        cell = self._cells[idx]
        current_path = zipsource.mapped(cell.file_path)
        if current_path == cell.file_path and zipsource.is_zip_temp(current_path):
            # Still in Explorer's one-file temp folder: fetch the neighbours, then move
            zipsource.expand_async(current_path, lambda files, copy: self._navigate_focused(delta))
            return
        parent_dir = current_path.parent

        # Get sorted media files in the same directory
        siblings = self._siblings_for(parent_dir)
        if not siblings:
            return

        # Find current position in directory listing
        try:
            pos = [str(f) for f in siblings].index(str(current_path))
        except ValueError:
            pos = 0

        new_pos = (pos + delta) % len(siblings)
        new_path = siblings[new_pos]

        if new_path == current_path:
            return

        # Update the cell with the new file
        self._replace_cell_file(idx, new_path)

    def _replace_cell_file(self, cell_idx, new_path):
        """Replace the file displayed in a cell with a new file."""
        new_path = Path(new_path)
        cell = self._cells[cell_idx]

        # Cleanup old media
        cell.cleanup()
        if hasattr(cell, '_label'):
            cell._label.deleteLater()
            del cell._label
        if hasattr(cell, '_video_widget'):
            cell._video_widget.deleteLater()
            del cell._video_widget
        cell._pixmap = None
        cell._movie = None
        cell._player = None
        cell._audio = None

        # Update file path and aspect
        cell.file_path = new_path
        new_aspect = _get_aspect(new_path)
        cell.aspect = new_aspect
        self.file_paths[cell_idx] = new_path
        self._aspects[cell_idx] = new_aspect

        # Setup new media
        if is_image(new_path):
            cell._setup_image()
        elif is_video(new_path):
            cell._setup_video()

        # Re-layout and render content at current cell size
        self._do_layout()
        w, h = cell.width(), cell.height()
        if hasattr(cell, '_label'):
            cell._label.setGeometry(0, 0, w, h)
            cell._label.show()
            if getattr(cell, '_movie', None):
                cell._on_movie_frame()
            elif cell._pixmap:
                fw, fh = fit_size(cell._pixmap.width(), cell._pixmap.height(), w, h)
                scaled = cell._pixmap.scaled(fw, fh, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
                cell._label.setPixmap(scaled)
        if hasattr(cell, '_video_widget'):
            cell._video_widget.setGeometry(0, 0, w, h)
            cell._video_widget.show()

    def dragEnterEvent(self, event: QDragEnterEvent):
        if zipsource.can_drop(event.mimeData()):
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent):
        event.acceptProposedAction()
        zipsource.handle_drop(event.mimeData(), self._add_dropped)

    def _add_dropped(self, paths):
        new_files = [p for p in paths if p.is_file() and (is_image(p) or is_video(p))]
        if new_files:
            self._add_files(new_files)

    def _add_files(self, new_files):
        """Add new files to the grid dynamically."""
        for fp in new_files:
            if fp not in self.file_paths:
                self.file_paths.append(fp)
                a = _get_aspect(fp)
                self._aspects.append(a)
                idx = len(self._cells)
                cell = GridCell(idx, fp, a, self)
                cell.remove_requested.connect(self._remove_cell)
                self._cells.append(cell)
        # Focus the last added cell
        if self._cells:
            self._set_focused_cell(len(self._cells) - 1)
        self._do_layout()

    def closeEvent(self, event):
        self._unregister_viewer()
        for cell in self._cells:
            cell.cleanup()
        self.closed.emit()
        super().closeEvent(event)
