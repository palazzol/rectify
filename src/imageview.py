# Source - https://stackoverflow.com/a
# Posted by ekhumoro, modified by community. See post 'Timeline' for change history
# Retrieved 2025-11-09, License - CC BY-SA 4.0

from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtWidgets import QGraphicsView, QGraphicsScene, QGraphicsPixmapItem
from typing import cast

import math

import numpy as np

from undoredo import undoContext, UndoContext
from marker import Marker
from constraint import ConstraintDialog
from targetdialog import TargetDialog
from project import MarkerData
from solver3 import NLLSSolver

SCALE_FACTOR = 1.25

# Grid lines drawn through the marker targets, mapped back onto the image
GRID_X_COLOR = QtGui.QColor(0, 220, 255)    # lines of constant target X
GRID_Y_COLOR = QtGui.QColor(255, 160, 0)    # lines of constant target Y
GRID_LINE_WIDTH = 1                         # screen pixels
MAX_FULL_GRID_LINES = 1000                  # per axis, for the full grid (F)
# Error arrows: from each marker toward where the fit says it should be.
# They are drawn in screen pixels (constant size at any zoom), magnified:
# each image pixel of error is ERROR_ARROW_GAIN screen pixels of arrow.
ERROR_COLOR = QtGui.QColor(255, 40, 200)
ERROR_ARROW_GAIN = 50.0
ERROR_ARROW_WIDTH = 2                       # screen pixels
ERROR_HEAD = 8.0                            # arrowhead length, screen pixels
ERROR_MIN_PX = 0.05                         # smaller errors are not drawn
# Stacking: photo (0) < grid lines < markers < error arrows
GRID_Z = 1
MARKER_Z = 2
ERROR_Z = 3

# An arrow from (0, 0) along v (screen pixels), with a text label at its tip.
# It ignores the view transform, so it keeps its size when zooming.
def _errorArrow(v: np.ndarray, label: str) -> QtWidgets.QGraphicsItem:
    length = float(np.hypot(*v))
    u = v / length
    tip = QtCore.QPointF(*v)
    path = QtGui.QPainterPath(QtCore.QPointF(0, 0))
    path.lineTo(tip)
    head = min(ERROR_HEAD, length)
    for side in (1, -1):
        # Arrowhead barbs, 25 degrees either side of the shaft
        c, s = np.cos(np.radians(25)), side * np.sin(np.radians(25))
        back = np.array([-(u[0] * c - u[1] * s), -(u[0] * s + u[1] * c)]) * head
        path.moveTo(tip)
        path.lineTo(tip + QtCore.QPointF(*back))
    pen = QtGui.QPen(ERROR_COLOR, ERROR_ARROW_WIDTH)
    pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    arrow = QtWidgets.QGraphicsPathItem(path)
    arrow.setPen(pen)
    arrow.setFlag(QtWidgets.QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
    arrow.setAcceptedMouseButtons(QtCore.Qt.MouseButton.NoButton)
    # Label on a dark box, so it reads against a busy photo
    box = QtWidgets.QGraphicsRectItem(arrow)
    box.setBrush(QtGui.QColor(0, 0, 0, 170))
    box.setPen(QtGui.QPen(QtCore.Qt.PenStyle.NoPen))
    text = QtWidgets.QGraphicsSimpleTextItem(label, box)
    text.setBrush(ERROR_COLOR)
    font = text.font()
    font.setBold(True)
    text.setFont(font)
    pad = 2.0
    r = text.boundingRect().adjusted(-pad, -pad, pad, pad)
    box.setRect(r)
    # Put the label just beyond the tip, on the side the arrow points to
    gap = 4.0
    box.setPos(tip.x() + u[0] * gap - r.left() - (r.width() if u[0] < 0 else 0),
               tip.y() + u[1] * gap - r.top() - (r.height() if u[1] < 0 else 0))
    return arrow

# Clip the image line l·(x, y, 1) = 0 to rect, keeping only the part in front
# of the horizon (w·(x, y, 1) > 0, where w is the transform's last row).
# Returns (x1, y1, x2, y2), or None if no part of the line is visible.
def _clipLine(l: np.ndarray, w: np.ndarray,
              rect: QtCore.QRectF) -> tuple[float, float, float, float] | None:
    a, b, c = l
    norm = np.hypot(a, b)
    if norm == 0:
        return None
    # Parametrize the line: a point on it plus t times its direction
    p0 = np.array([-a * c, -b * c]) / norm**2
    d = np.array([-b, a]) / norm
    tmin, tmax = -np.inf, np.inf
    # Each constraint is k0 + k1*t >= 0
    bounds = [
        (p0[0] - rect.left(), d[0]), (rect.right() - p0[0], -d[0]),
        (p0[1] - rect.top(), d[1]), (rect.bottom() - p0[1], -d[1]),
        (w[0] * p0[0] + w[1] * p0[1] + w[2], w[0] * d[0] + w[1] * d[1]),
    ]
    for k0, k1 in bounds:
        if abs(k1) < 1e-15:
            if k0 < 0:
                return None
        elif k1 > 0:
            tmin = max(tmin, -k0 / k1)
        else:
            tmax = min(tmax, -k0 / k1)
    if not (tmin < tmax) or not np.isfinite(tmin) or not np.isfinite(tmax):
        return None
    p1, p2 = p0 + tmin * d, p0 + tmax * d
    return float(p1[0]), float(p1[1]), float(p2[0]), float(p2[1])

class ImageView(QGraphicsView):
    coordinatesChanged = QtCore.Signal(QtCore.QPointF)

    def __init__(self, parent: QtWidgets.QWidget | None, statusbar: QtWidgets.QStatusBar) -> None:
        super().__init__(parent)
        self.statusbar = statusbar
        self._zoom = 0
        self._pinned = False
        self._empty = True
        self._scene = QGraphicsScene(self)
        self._photo = QGraphicsPixmapItem()
        self._photo.setShapeMode(QGraphicsPixmapItem.ShapeMode.BoundingRectShape)
        self._scene.addItem(self._photo)
        self.setScene(self._scene)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setBackgroundBrush(QtGui.QBrush(QtGui.QColor(30, 30, 30)))
        self.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)

        #self._scene.selectionChanged.connect(self.handleSelectionChange)
        self.markerlist: list[Marker] = []

        # Latest solved transform (image -> target coordinates), or None
        self._transform: np.ndarray | None = None
        # Lines through the marker targets, mapped back onto the image
        self._gridLines: list[QtWidgets.QGraphicsLineItem] = []
        self._gridVisible = True
        # While set (F held down), draw every whole target unit instead
        self._fullGrid = False
        # Arrows from each marker toward where the fit says it should be
        self._errorArrows: list[QtWidgets.QGraphicsItem] = []
        self._errorsVisible = True
        # Re-solve once control returns to the event loop, so a burst of
        # changes (loading a project, an undo group) is solved only once
        self._solveTimer = QtCore.QTimer(self)
        self._solveTimer.setSingleShot(True)
        self._solveTimer.setInterval(0)
        self._solveTimer.timeout.connect(self.updateSolution)

    def contextMenuEvent(self, event: QtGui.QContextMenuEvent) -> None:
        if self._photo.isUnderMouse():
            # Let a marker under the cursor show its own menu
            if any(isinstance(item, Marker) for item in self.items(QtCore.QRect(event.x(), event.y(), 1, 1))):
                super().contextMenuEvent(event) # Handle Items first
            else:
                context_menu = QtWidgets.QMenu(self)
                create_marker_action = QtGui.QAction("Create &Marker", self)
                create_marker_action.setShortcut("M")
                create_marker_action.triggered.connect(self.createMarkerAtMenuPos)
                context_menu.addAction(create_marker_action)
                self.menupos = event.globalPos() # save this as the menu action needs it
                if len(self._scene.selectedItems()) > 1:
                    create_constraint_action = QtGui.QAction("Create &Constraint", self)
                    create_constraint_action.setShortcut("C")
                    create_constraint_action.triggered.connect(self.createConstraint)
                    context_menu.addAction(create_constraint_action)
                context_menu.exec(event.globalPos())

    # Atomic Action
    def createMarkerAtMenuPos(self) -> None:
        with undoContext("Create Marker") as uctx:
            pos = self.mapFromGlobal(self.menupos)
            point = self.mapToScene(pos)
            self.createMarker(uctx, point)
            self.statusbar.showMessage("Create Marker")

    # Atomic Action
    def createMarkerAtCursor(self) -> None:
        with undoContext("Create Marker") as uctx:
            viewpos = self.mapFromGlobal(QtGui.QCursor.pos())
            point = self.mapToScene(viewpos)
            self.createMarker(uctx, point)
            self.statusbar.showMessage("Create Marker")

    def createMarker(self, uctx: UndoContext, point: QtCore.QPointF, mid: int | None = None,
                     target_x: float | None = None, target_y: float | None = None) -> None:
        marker = self._addMarker(point, mid, target_x, target_y)
        #print(f'Created marker id={marker.mid}')
        uctx.recordAction(self.deleteMarker, uctx, marker.mid)

    def _addMarker(self, point: QtCore.QPointF, mid: int | None = None,
                   target_x: float | None = None, target_y: float | None = None) -> Marker:
        marker = Marker(self, point, mid, target_x, target_y)
        marker.setZValue(MARKER_Z)
        self._scene.addItem(marker)
        self.markerlist.append(marker)
        marker.update()
        self.markersChanged()
        return marker

    # Not undoable - used when loading a project or a new image
    def clearMarkers(self) -> None:
        for marker in self.markerlist:
            self._scene.removeItem(marker)
        self.markerlist.clear()
        self.markersChanged()

    # Not undoable - used when loading a project
    def setMarkers(self, markers: list[MarkerData]) -> None:
        self.clearMarkers()
        for m in markers:
            self._addMarker(QtCore.QPointF(m.x, m.y), m.mid, m.target_x, m.target_y)

    def markerData(self) -> list[MarkerData]:
        return [MarkerData(m.mid, m.pos().x(), m.pos().y(), m.targetX(), m.targetY())
                for m in self.markerlist]

    def deleteMarker(self, uctx: UndoContext, mid: int ) -> None:
        marker = self.getItemById(mid)
        pos,mid = marker.pos(),marker.mid
        target_x,target_y = marker.targetX(),marker.targetY()
        self.markerlist.remove(marker)
        self._scene.removeItem(marker)
        self.markersChanged()
        #print(f'Deleted marker id={id}')
        uctx.recordAction(self.createMarker, uctx, pos, mid, target_x, target_y)

    # Atomic Action
    def deleteSelection(self) -> None:
        selectedItems = self._scene.selectedItems().copy()
        if len(selectedItems) == 0:
            return
        with undoContext("Delete Selection") as uctx:
            for item in selectedItems:
                mid = cast(Marker, item).mid
                self.deleteMarker(uctx, mid)
        self.statusbar.showMessage("Delete Selection")

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if not self.hasPhoto():
            return
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            #print('Begin Window Select')
            self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
            super().mousePressEvent(event)
        elif event.button() == QtCore.Qt.MouseButton.MiddleButton:
            #print('Begin Drag')
            self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
            fakeevent = QtGui.QMouseEvent(event.type(), event.pos(), QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.MouseButton.LeftButton, event.modifiers())
            super().mousePressEvent(fakeevent)

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        if not self.hasPhoto():
            return
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            #print('End Window Select')
            self.setDragMode(QtWidgets.QGraphicsView.DragMode.NoDrag)
            super().mouseReleaseEvent(event)
        elif event.button() == QtCore.Qt.MouseButton.MiddleButton:
            if self.dragMode() == QGraphicsView.DragMode.ScrollHandDrag:
                #print('End Drag')
                self.setDragMode(QtWidgets.QGraphicsView.DragMode.NoDrag)
                fakeevent = QtGui.QMouseEvent(event.type(), event.pos(), QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.MouseButton.LeftButton, event.modifiers())
                super().mouseReleaseEvent(fakeevent)

    def hasPhoto(self) -> bool:
        return not self._empty

    def resetView(self, scale: float = 1.0) -> None:
        rect = QtCore.QRectF(self._photo.pixmap().rect())
        if not rect.isNull():
            self.setSceneRect(rect)
            if (scale := max(1, scale)) == 1:
                self._zoom = 0
            if self.hasPhoto():
                unity = self.transform().mapRect(QtCore.QRectF(0, 0, 1, 1))
                self.scale(1 / unity.width(), 1 / unity.height())
                viewrect = self.viewport().rect()
                scenerect = self.transform().mapRect(rect)
                factor = min(viewrect.width() / scenerect.width(),
                             viewrect.height() / scenerect.height()) * scale
                self.scale(factor, factor)
                if not self.zoomPinned():
                    self.centerOn(self._photo)
                self.updateCoordinates()

    def setPhoto(self, pixmap: QtGui.QPixmap | None = None) -> None:
        if pixmap and not pixmap.isNull():
            self._empty = False
            #self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
            self._photo.setPixmap(pixmap)
        else:
            self._empty = True
            #self.setDragMode(QGraphicsView.DragMode.NoDrag)
            self._photo.setPixmap(QtGui.QPixmap())
        if not (self.zoomPinned() and self.hasPhoto()):
            self._zoom = 0
        self.resetView(SCALE_FACTOR ** self._zoom)
        # The grid lines are clipped to the photo
        self.markersChanged()

    def zoomLevel(self) -> float:
        return self._zoom

    def zoomPinned(self) -> bool:
        return self._pinned

    def setZoomPinned(self, enable: bool) -> None:
        self._pinned = bool(enable)

    def zoom(self, step: float) -> None:
        zoom = max(0, self._zoom + (step := int(step)))
        if zoom != self._zoom:
            self._zoom = zoom
            if self._zoom > 0:
                if step > 0:
                    factor = SCALE_FACTOR ** step
                else:
                    factor = 1 / SCALE_FACTOR ** abs(step)
                self.scale(factor, factor)
            else:
                self.resetView()

    def wheelEvent(self, event: QtGui.QWheelEvent) -> None:
        delta = event.angleDelta().y()
        self.zoom(delta and delta // abs(delta))

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:
        super().resizeEvent(event)
        self.resetView()

    def toggleDragMode(self) -> None:
        if self.dragMode() == QGraphicsView.DragMode.ScrollHandDrag:
            self.setDragMode(QtWidgets.QGraphicsView.DragMode.NoDrag)
        elif not self._photo.pixmap().isNull():
            self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)

    def updateCoordinates(self, pos: QtCore.QPoint | None = None) -> None:
        if self._photo.isUnderMouse():
            if pos is None:
                pos = self.mapFromGlobal(QtGui.QCursor.pos())
            # Fractional Pixels! Yay!
            point = self.mapToScene(pos)
        else:
            point = QtCore.QPointF()
        self.coordinatesChanged.emit(point)

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        self.updateCoordinates(event.position().toPoint())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: QtCore.QEvent) -> None:
        self.coordinatesChanged.emit(QtCore.QPointF())
        super().leaveEvent(event)

    #def handleSelectionChange(self):
    #    print('Selection Changed!')

    # Atomic Action
    def setSelectionDeltaPos(self, delta_pos: QtCore.QPointF) -> None:
        with undoContext("Move Selection") as uctx:
            for item in self._scene.selectedItems():
                new_pos = item.pos()
                old_pos = new_pos - delta_pos
                marker = cast(Marker, item)
                uctx.recordAction(self.moveMarker, uctx, marker.mid, old_pos)
        # The markers were already moved by dragging
        self.markersChanged()
        self.statusbar.showMessage("Move Selection")

    def moveMarker(self, uctx: UndoContext, mid, pos: QtCore.QPointF) -> None:
        item = self.getItemById(mid)
        old_pos = item.pos()
        uctx.recordAction(self.moveMarker, uctx, mid, old_pos)
        item.setPos(pos)
        self.markersChanged()

    def setMarkerTargets(self, uctx: UndoContext, mid: int,
                         target_x: float | None, target_y: float | None) -> None:
        marker = self.getItemById(mid)
        uctx.recordAction(self.setMarkerTargets, uctx, mid, marker.targetX(), marker.targetY())
        marker.setTargetX(target_x)
        marker.setTargetY(target_y)
        self.markersChanged()

    def markerAtCursor(self) -> Marker | None:
        viewpos = self.mapFromGlobal(QtGui.QCursor.pos())
        for item in self.items(viewpos):
            if isinstance(item, Marker):
                return item
        return None

    # Atomic Action
    def editTargetsAtCursor(self) -> None:
        marker = self.markerAtCursor()
        if marker is None:
            return
        mid = marker.mid
        old = (marker.targetX(), marker.targetY())
        dialog = TargetDialog(self, mid, *old)
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        new = dialog.targets()
        if new == old:
            return
        with undoContext("Set Marker Target") as uctx:
            self.setMarkerTargets(uctx, mid, *new)
        self.statusbar.showMessage("Set Marker Target")

    # Minimum constraints for a unique solution: the homography has 8 parameters
    MIN_SOLVE_CONSTRAINTS = 8

    # Solve for the transformation matrix, using every marker's
    # target X and Y (where set) as constraints.
    # Returns (matrix or None, status message).
    def _computeTransform(self, verbose: bool) -> tuple[np.ndarray | None, str]:
        solver = NLLSSolver()
        for marker in self.markerlist:
            pos = marker.pos()
            if (target_x := marker.targetX()) is not None:
                solver.CreateXConstraint(pos.x(), pos.y(), target_x, emit=False)
            if (target_y := marker.targetY()) is not None:
                solver.CreateYConstraint(pos.x(), pos.y(), target_y, emit=False)
        count = len(solver.xconstraints) + len(solver.yconstraints)
        if count < self.MIN_SOLVE_CONSTRAINTS:
            return None, f"Solve: {count} target values set, at least {self.MIN_SOLVE_CONSTRAINTS} are needed"
        T = solver.ComputeSolution(verbose=verbose)
        if not np.all(np.isfinite(T)):
            return None, "Solve: no valid solution"
        return T, f"Solved with {count} constraints"

    # Solve, printing the result and showing a status message (used by S).
    # Returns the matrix, or None if it can't be computed.
    def solveTransform(self) -> np.ndarray | None:
        T, msg = self._computeTransform(verbose=True)
        self.statusbar.showMessage(msg)
        self._setTransform(T)
        return T

    # Call after any change to the markers: re-solves on the next event loop pass
    def markersChanged(self) -> None:
        self._solveTimer.start()

    # Re-solve quietly and redraw the grid lines
    def updateSolution(self) -> None:
        self._solveTimer.stop()
        T, _ = self._computeTransform(verbose=False)
        self._setTransform(T)

    def _setTransform(self, T: np.ndarray | None) -> None:
        self._transform = T
        self._rebuildGridLines()
        self._rebuildErrorArrows()
        # The cursor's grid coordinates change with the solution
        self.updateCoordinates()

    # Map an image point to target (grid) coordinates with the current
    # solution. Returns None if there is no solution, or the point is
    # beyond the horizon.
    def toTarget(self, point: QtCore.QPointF) -> tuple[float, float] | None:
        T = self._transform
        if T is None:
            return None
        p = T @ [point.x(), point.y(), 1.0]
        if p[2] <= 0:
            return None
        return float(p[0] / p[2]), float(p[1] / p[2])

    def errorsVisible(self) -> bool:
        return self._errorsVisible

    def setErrorsVisible(self, visible: bool) -> None:
        self._errorsVisible = visible
        for item in self._errorArrows:
            item.setVisible(visible)

    # Where the fit says each marker should be, in image coordinates.
    # With both targets set, that is the image point mapping to (target X,
    # target Y): where the marker's two grid lines cross. With one target,
    # it is the nearest point on that target's grid line.
    # Returns [(marker, error vector (dx, dy) in image pixels)].
    def markerErrors(self) -> list[tuple[Marker, np.ndarray]]:
        T = self._transform
        if T is None:
            return []
        errors = []
        for m in self.markerlist:
            p = np.array([m.pos().x(), m.pos().y()])
            tx, ty = m.targetX(), m.targetY()
            if tx is not None and ty is not None:
                q = np.linalg.solve(T, [tx, ty, 1.0])
                if q[2] == 0:
                    continue
                fitted = q[:2] / q[2]
            elif tx is not None or ty is not None:
                l = T[0] - tx * T[2] if tx is not None else T[1] - ty * T[2]
                n = l[:2]
                # Foot of the perpendicular from p to the line l·(x, y, 1) = 0
                fitted = p - (n @ p + l[2]) / (n @ n) * n
            else:
                continue
            errors.append((m, fitted - p))
        return errors

    def _rebuildErrorArrows(self) -> None:
        for item in self._errorArrows:
            self._scene.removeItem(item)
        self._errorArrows.clear()
        for m, err in self.markerErrors():
            size = float(np.hypot(*err))
            if size < ERROR_MIN_PX:
                continue
            item = _errorArrow(err * ERROR_ARROW_GAIN, f"{size:.1f} px")
            item.setPos(m.pos())
            item.setZValue(ERROR_Z)
            item.setVisible(self._errorsVisible)
            self._scene.addItem(item)
            self._errorArrows.append(item)

    def gridVisible(self) -> bool:
        return self._gridVisible

    def setGridVisible(self, visible: bool) -> None:
        self._gridVisible = visible
        for line in self._gridLines:
            line.setVisible(self._gridShown())

    # The full grid is shown even when G has turned the grid lines off
    def _gridShown(self) -> bool:
        return self._gridVisible or self._fullGrid

    def fullGrid(self) -> bool:
        return self._fullGrid

    # Show a line at every whole target unit across the photo (True), or
    # only the lines through the marker targets (False)
    def setFullGrid(self, full: bool) -> None:
        if full != self._fullGrid:
            self._fullGrid = full
            self._rebuildGridLines()

    # Whole target values whose lines cross the photo, for the full grid.
    # Returns (xs, ys), or None if the photo reaches the horizon or the grid
    # would have too many lines to draw.
    def _fullGridValues(self, T: np.ndarray, rect: QtCore.QRectF) -> tuple[list[float], list[float]] | None:
        corners = np.array([[rect.left(), rect.right(), rect.right(), rect.left()],
                            [rect.top(), rect.top(), rect.bottom(), rect.bottom()],
                            [1, 1, 1, 1]])
        p = T @ corners
        if np.any(p[2] <= 0):
            return None
        # Without the horizon the photo maps to a convex quad, so the target
        # extents are at its corners
        tx, ty = p[0] / p[2], p[1] / p[2]
        xs = range(math.ceil(tx.min()), math.floor(tx.max()) + 1)
        ys = range(math.ceil(ty.min()), math.floor(ty.max()) + 1)
        if len(xs) > MAX_FULL_GRID_LINES or len(ys) > MAX_FULL_GRID_LINES:
            return None
        return [float(x) for x in xs], [float(y) for y in ys]

    def _rebuildGridLines(self) -> None:
        for line in self._gridLines:
            self._scene.removeItem(line)
        self._gridLines.clear()
        T = self._transform
        if T is None or not self.hasPhoto():
            return
        rect = QtCore.QRectF(self._photo.pixmap().rect())
        full = self._fullGridValues(T, rect) if self._fullGrid else None
        if full is not None:
            xs, ys = full
        else:
            if self._fullGrid:
                self.statusbar.showMessage("Full grid: too many lines to draw")
            xs = sorted({x for m in self.markerlist if (x := m.targetX()) is not None})
            ys = sorted({y for m in self.markerlist if (y := m.targetY()) is not None})
        # A homography maps lines to lines. Target X = c is the set of image
        # points p (homogeneous) with T[0]·p = c * T[2]·p, i.e. the image line
        # (T[0] - c*T[2])·p = 0. Likewise for Y with T[1].
        lines = [(T[0] - c * T[2], GRID_X_COLOR) for c in xs] + \
                [(T[1] - c * T[2], GRID_Y_COLOR) for c in ys]
        for l, color in lines:
            segment = _clipLine(l, T[2], rect)
            if segment is None:
                continue
            pen = QtGui.QPen(color)
            pen.setCosmetic(True)  # constant on-screen width at any zoom
            pen.setWidth(GRID_LINE_WIDTH)
            item = QtWidgets.QGraphicsLineItem(QtCore.QLineF(*segment))
            item.setPen(pen)
            item.setZValue(GRID_Z)
            item.setVisible(self._gridShown())
            self._scene.addItem(item)
            self._gridLines.append(item)

    def photoImage(self) -> QtGui.QImage:
        return self._photo.pixmap().toImage()

    def createConstraint(self) -> None:
        dialog = ConstraintDialog(self)
        dialog.exec()

    # TBD - we can make this more efficient later 
    # by using a dict of ids to items
    def getItemById(self, mid: int) -> Marker:
        for item in self.markerlist:
            if item.mid == mid:
                return item
        raise KeyError
