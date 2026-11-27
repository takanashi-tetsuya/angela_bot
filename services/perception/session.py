"""Manage one explicit screen grant and invalidate in-flight inference before revocation returns."""
import asyncio
import math
from time import perf_counter

from .vision import LocalQwenVision, SensitiveScene
from .layout import layout_regions
from .inspection import InspectionResult, refine_once
from .world import Detection, FrameDifference, FULL, center, inside, overlap, within


class _ChangedFrame:
    """Keep one masked frame and the union of unsent changes within a single consent grant."""
    def __init__(self):
        self.clear()

    def clear(self):
        self.pixels = self.dirty = self.masked = None

    def merge(self, pixels, dirty, masked):
        self.pixels, self.masked = pixels, masked
        if dirty is None:
            return
        old = self.dirty
        self.dirty = dirty if old is None else (
            min(old[0], dirty[0]), min(old[1], dirty[1]), max(old[2], dirty[2]), max(old[3], dirty[3]))


class _InspectionRequest:
    def __init__(self):
        self.result = asyncio.get_running_loop().create_future()
        self.waiters = 0
        self.sampled = False
        self.job = None


class ScreenAwareness:
    FRAME_INTERVAL = 1.
    MODEL_INTERVAL = 5.
    BUSY_MODEL_INTERVAL = 12.

    def __init__(self, exploration, notify, wake, *, on_drop=None, provider_factory=None, vision_factory=LocalQwenVision):
        self.exploration, self.notify, self.wake = exploration, notify, wake
        self.provider_factory, self.vision_factory = provider_factory, vision_factory
        self.on_drop = on_drop
        self.on_observation = None
        self.motion_surface = None
        self.defer_model = None
        self.scope = None
        self.portal = self.job = self.vision = None
        self._batch = _ChangedFrame()
        self._sensitive = False
        self._inspection = None
        self.generation = 0
        self.config_lock = asyncio.Lock()
        self.state = "off"
        self.detail = ""
        self.measurements = {"frames":0, "model_results":0, "sensitive":0, "fallbacks":0, "last_model_ms":None}

    @property
    def inspection_pending(self):
        return self._inspection is not None and not self._inspection.result.done()

    def discard_buffered_frames(self):
        self._batch.clear()

    async def inspect_now(self, timeout=18.):
        """Request a fresh privacy-checked inference from the existing capture loop."""
        if self.state != "active" or not self.portal or self.portal.state != "active":
            return InspectionResult("not_shared")
        if not self.vision or not self.vision.installed:
            return InspectionResult("unavailable")
        epoch = self.generation
        timeout = min(45., max(0., float(timeout)))
        if not self.inspection_pending:
            self._inspection = _InspectionRequest()
        request = self._inspection
        request.waiters += 1
        try:
            result = await asyncio.wait_for(asyncio.shield(request.result), timeout)
            if epoch != self.generation or self.state != "active" or not self.portal or self.portal.state != "active":
                return InspectionResult("not_shared")
            return result
        except TimeoutError:
            return InspectionResult("unavailable")
        finally:
            request.waiters -= 1
            if request.waiters == 0 and self._inspection is request:
                self._inspection = None
                if not request.result.done() and request.job:
                    request.job.cancel()
                request.result.cancel()

    def _finish_inspection(self, request, result):
        if request is not None and request is self._inspection and not request.result.done():
            request.result.set_result(result)

    async def status(self, state, detail=""):
        self.state, self.detail = state, detail
        scope = {"scope":self.scope} if self.scope else {}
        await self.notify("autonomy.perception.status", state=state, detail=detail, **scope)

    async def stop(self, state="revoked", *, notify=True, connected=True):
        async with self.config_lock:
            await self._stop(state, notify=notify, connected=connected)

    async def _halt_presentation(self, reason, connected=True):
        feedback = [self.exploration.interrupt(reason, notify=connected)]
        if self.on_drop:
            feedback.append(self.on_drop())
        try:
            async with asyncio.timeout(1.5):
                await asyncio.gather(*feedback, return_exceptions=True)
        except TimeoutError:
            pass

    async def _stop(self, state, *, notify=True, connected=True):
        self.generation += 1
        self.state = state
        self._finish_inspection(self._inspection, InspectionResult("not_shared"))
        self._batch.clear()
        self._sensitive = False
        self.measurements.update(frames=0, model_results=0, sensitive=0, fallbacks=0, last_model_ms=None)
        portal, self.portal = self.portal, None
        job, self.job = self.job, None
        model, self.vision = self.vision, None
        self.exploration.clear()
        self.wake()
        teardown = [self._halt_presentation("consent_ended", connected)]
        if job and job is not asyncio.current_task():
            job.cancel()
            teardown.append(job)
        if portal:
            teardown.append(portal.close())
        if model:
            teardown.append(model.close())
        await asyncio.gather(*teardown, return_exceptions=True)
        if notify:
            await self.status(state)

    async def configure(self, data):
        async with self.config_lock:
            await self._configure(data)

    async def _configure(self, data):
        operation = data["operation"]
        if operation != "start":
            await self._stop("paused" if operation == "pause" else "revoked")
            return
        await self._stop("off", notify=False)
        self.scope = {k:data[k] for k in ("source","region","excluded_apps")}
        epoch = self.generation
        await self.status("requesting", "請在 KDE 選擇分享來源。")
        self.job = asyncio.create_task(self._capture(epoch, data))

    async def _capture(self, epoch, options):
        def revoked(reason):
            if epoch != self.generation:
                return
            # Drop access synchronously, even while a model call awaits a response.
            self.state = "revoked"
            self._finish_inspection(self._inspection, InspectionResult("not_shared"))
            self._batch.clear()
            self._sensitive = False
            self.exploration.clear()
            self.wake()
            asyncio.create_task(self._finish_revocation(epoch, reason))

        try:
            factory = self.provider_factory
            if factory is None:
                from .portal import ScreenPortal
                factory = ScreenPortal
            portal = self.portal = factory(on_revoke=revoked)
            await portal.open(source=options["source"], region=tuple(options["region"]),
                              excluded_apps=options["excluded_apps"])
            if epoch != self.generation or portal.state != "active" or self.state != "requesting":
                return
            vision = self.vision = self.vision_factory()
            await self.status("active", "本機分析" if vision.installed else "本機變化偵測；視覺模型未安裝")
            diff = FrameDifference()
            retry_after = 0.
            was_installed = vision.installed
            geometry = None
            last_large_change = -1e20
            last_model_start = -math.inf
            refresh = False
            loop = asyncio.get_running_loop()
            while self.state == "active" and epoch == self.generation:
                try:
                    frame = await asyncio.wait_for(portal.frame(), 5.)
                except TimeoutError:
                    frame = None
                # The owner can revoke between the reader returning a buffer and
                # this coroutine resuming. Never forward that buffer to inference.
                if epoch != self.generation or self.state != "active" or portal.state != "active":
                    return
                now = self.exploration.clock()
                if vision.installed != was_installed or (retry_after and now >= retry_after):
                    was_installed, retry_after, refresh = vision.installed, 0., True
                batch = self._batch
                if frame is not None:
                    self.measurements["frames"] += 1
                    current_geometry = (portal.display, tuple(portal.region), frame.shape,
                                        getattr(portal, "geometry_revision", 0))
                    if geometry is not None and current_geometry != geometry:
                        batch.clear()
                        self.exploration.clear()
                        self.wake()
                        await self._halt_presentation("geometry_changed")
                        if epoch != self.generation or self.state != "active" or portal.state != "active":
                            return
                        diff.previous = None
                        last_large_change = -1e20
                    geometry = current_geometry
                    masked = self._exclude_avatar(portal, frame)
                    change = diff.scan(frame)
                    if diff.changed_fraction > .35:
                        if now-last_large_change <= 8:
                            self.exploration.world.quiet_until = now + self.BUSY_MODEL_INTERVAL
                        last_large_change = now
                    if self.inspection_pending:
                        self._inspection.sampled = True
                        batch.merge(frame, FULL, masked)
                    elif change is not None or refresh or batch.pixels is not None:
                        batch.merge(frame, change, masked)
                    frame = None
                if refresh and batch.pixels is not None:
                    batch.dirty, refresh = FULL, False
                interval = self.BUSY_MODEL_INTERVAL if now < self.exploration.world.quiet_until else self.MODEL_INTERVAL
                use_model = was_installed and now >= retry_after
                inspection = self._inspection if self.inspection_pending and self._inspection.sampled else None
                if inspection and not use_model:
                    self._finish_inspection(inspection, InspectionResult("unavailable"))
                    inspection = None
                if inspection:
                    interval = self.MODEL_INTERVAL
                ready = loop.time() - last_model_start >= interval if use_model else not self._sensitive
                if use_model and not inspection and self.defer_model and self.defer_model():
                    ready = False
                if batch.dirty is not None and ready:
                    if use_model:
                        last_model_start = loop.time()
                    failed = await self._process_batch(epoch, portal, vision, batch, now, retry_after, inspection)
                    if failed:
                        retry_after = self.exploration.clock() + 20
                    if retry_after:
                        batch.dirty = None  # Keep the latest frame for the bounded retry, even if delivery stops.
                    else:
                        batch.clear()
                await asyncio.sleep(self.FRAME_INTERVAL)
        except asyncio.CancelledError:
            raise
        except Exception:
            if epoch == self.generation:
                state = getattr(self.portal, "state", "unavailable")
                asyncio.create_task(self._finish_revocation(epoch, state,
                    "擷取不可用，請檢查來源、排除條件與 KDE 授權。"))

    async def _process_batch(self, epoch, portal, vision, batch, now, retry_after, inspection):
        analysis = self._analyse(epoch, portal, vision, batch.pixels, batch.dirty, now, retry_after,
                                 batch.masked, inspection)
        if not inspection:
            return await analysis
        # All callers share this single inference. Cancelling the last waiter
        # releases its model request without terminating the authorized reader.
        inspection.job = asyncio.create_task(analysis)
        try:
            return await inspection.job
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return False
        finally:
            inspection.job = None

    async def _finish_revocation(self, epoch, reason, detail=""):
        async with self.config_lock:
            if epoch == self.generation:
                state = reason if reason in {"locked","revoked","paused","unavailable","denied"} else "unavailable"
                await self._stop(state, notify=False)
                await self.status(state, detail)

    def _exclude_avatar(self, portal, pixels):
        surface = self.motion_surface() if self.motion_surface else None
        if not surface or not portal.display:
            return None
        if portal.display == surface["display"]:
            x, y, w, h = (surface[k] for k in ("x","y","width","height"))
            self.exploration.origin = (x+w/2, y+h/2)
            bounds = (max(0.,x), max(0.,y), min(1.,x+w), min(1.,y+h))
        else:
            bounds = surface.get("masks", {}).get(portal.display)
            if bounds is None:
                return None
        x, y, x1, y1 = bounds
        rx, ry, rw, rh = portal.region
        height, width = pixels.shape[:2]
        left, top = max(0,math.floor((x-rx)/rw*width)), max(0,math.floor((y-ry)/rh*height))
        right, bottom = min(width,math.ceil((x1-rx)/rw*width)), min(height,math.ceil((y1-ry)/rh*height))
        if left < right and top < bottom:
            pixels[top:bottom,left:right] = 0
        return bounds

    async def _analyse(self, epoch, portal, vision, frame, change, now, retry_after, masked=None, inspection=None):
        if self.state != "active" or epoch != self.generation or portal.state != "active":
            return
        if self._sensitive:
            # Re-enable presentation only after the entire authorized crop has been reclassified.
            change = FULL
        region = tuple(portal.region)
        outer = (region[0], region[1], region[0]+region[2], region[1]+region[3])
        dirty = within(outer, change)
        # Enlarge a dirty region to cover the known object. This prevents a changed
        # label from becoming a second object or erasing the rest of a tracked chart.
        scan = list(dirty)
        world = self.exploration.world
        for obj in world.objects.values():
            if overlap(obj.bounds, dirty) > 0:
                for k in (0,1):
                    scan[k] = min(scan[k], obj.bounds[k])
                    scan[k+2] = max(scan[k+2], obj.bounds[k+2])
        h, w = frame.shape[:2]
        x0, y0, x1, y1 = ((scan[i]-outer[i%2])/region[2+i%2] for i in range(4))
        left, top = max(0,int(x0*w)), max(0,int(y0*h))
        right, bottom = min(w,math.ceil(x1*w)), min(h,math.ceil(y1*h))
        scan = within(outer, (left/w, top/h, right/w, bottom/h))
        detail = "本機分析"
        attempted = vision.installed and now >= retry_after
        failed = False
        try:
            if not attempted:
                raise FileNotFoundError
            began = perf_counter()
            detections = await vision.detect(frame[top:bottom,left:right], privacy_context=frame)
            if (inspection is not None and inspection is self._inspection and self.inspection_pending
                    and self.state == "active" and epoch == self.generation and portal.state == "active"):
                detections = await refine_once(vision, frame, detections)
            if self.state == "active" and epoch == self.generation:
                self.measurements["model_results"] += 1
                self.measurements["last_model_ms"] = round((perf_counter()-began)*1000, 1)
        except SensitiveScene as exc:
            if self.state == "active" and epoch == self.generation:
                self._sensitive = True
                state = "unconfirmed" if exc.args in {("uncertain",), ("unconfirmed",)} else "sensitive"
                self._finish_inspection(inspection, InspectionResult(state))
                self.measurements["sensitive"] += 1
                world.clear()
                self.wake()
                await self._halt_presentation("sensitive_view")
                if self.state == "active" and epoch == self.generation:
                    await self.status("active","敏感畫面已略過")
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A change has been measured. Its semantic identity is unknown.
            if self.state != "active" or epoch != self.generation or portal.state != "active":
                return
            failed = attempted
            state = "unconfirmed" if isinstance(exc, ValueError) else "unavailable"
            self._finish_inspection(inspection, InspectionResult(state))
            if self._sensitive:
                return failed
            self.measurements["fallbacks"] += 1
            detections = layout_regions(frame[top:bottom,left:right], changed=change != FULL)
            detail = "視覺模型暫時無法辨識；使用區域變化" if vision.installed else "本機變化偵測；視覺模型未安裝"
        if self.state != "active" or epoch != self.generation or portal.state != "active":
            return
        if inspection is not None and self._inspection is not inspection:
            return
        objects = [Detection(d.kind, within(scan, d.bounds), d.confidence, d.appearance, d.localized) for d in detections]
        if masked:
            objects = [obj for obj in objects if not inside(center(obj.bounds), masked)]
        world.update(objects, now, display=portal.display, region=scan, changed=dirty if change != FULL else None)
        self._sensitive = False
        if attempted and not failed:
            if inspection:
                self._finish_inspection(inspection, InspectionResult.from_detections(objects))
            if self.on_observation:
                self.on_observation()
        if detail != self.detail:
            await self.status("active", detail)
        self.wake()
        return failed
