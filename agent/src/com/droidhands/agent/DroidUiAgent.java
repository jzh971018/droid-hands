package com.droidhands.agent;

import android.accessibilityservice.AccessibilityServiceInfo;
import android.app.UiAutomation;
import android.graphics.Bitmap;
import android.graphics.Rect;
import android.net.LocalServerSocket;
import android.net.LocalSocket;
import android.os.Build;
import android.os.Bundle;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.Looper;
import android.os.SystemClock;
import android.view.InputDevice;
import android.view.KeyCharacterMap;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.accessibility.AccessibilityEvent;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.lang.reflect.Constructor;
import java.lang.reflect.Method;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;
import java.util.concurrent.atomic.AtomicReference;
import java.util.zip.CRC32;
import java.util.zip.Deflater;

/**
 * Minimal on-device UI & media bridge for droid-hands.
 *
 * Launched via:
 *   CLASSPATH=/data/local/tmp/droid-ui-agent.dex app_process / com.droidhands.agent.DroidUiAgent [socket_name]
 *
 * Protocol: newline-delimited JSON requests over LocalServerSocket (abstract namespace).
 * Responses are one JSON line, optionally followed by raw binary bytes when "bytes" > 0.
 */
public final class DroidUiAgent {
    private static final int PROTOCOL_VERSION = 1;
    private static final int FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES = 0x1;

    private final String socketName;
    private final long startMs = SystemClock.uptimeMillis();
    private final AtomicBoolean running = new AtomicBoolean(true);

    private HandlerThread uiThread;
    private UiAutomation uiAutomation;
    private LocalServerSocket serverSocket;

    // Live accessibility event tracker for zero-poll completion/idle detection.
    private final Object eventLock = new Object();
    private volatile long lastEventMs = SystemClock.uptimeMillis();
    private volatile long lastContentEventMs = SystemClock.uptimeMillis();
    private volatile long eventSeq = 0L;
    private volatile String lastEventPkg = "";

    // On-device IME self-healing watchdog.
    private final AtomicBoolean watchdogArmed = new AtomicBoolean(false);
    private final AtomicReference<String> watchdogIme = new AtomicReference<>("");
    private final AtomicLong watchdogTimeoutMs = new AtomicLong(3000L);
    private final AtomicLong lastClientActivityMs = new AtomicLong(SystemClock.uptimeMillis());
    private final AtomicBoolean clientConnected = new AtomicBoolean(false);
    private final AtomicLong clientDisconnectMs = new AtomicLong(0L);

    // Cached system service IPC binders (best-effort reflection, zero hard deps).
    private Object powerService;
    private Method isInteractiveMethod;
    private Object windowService;
    private Method isKeyguardLockedMethod;
    private Object clipboardService;
    private Method setPrimaryClipMethod;
    private Object inputManager;
    private Method inputInjectMethod;

    public static void main(String[] args) {
        String sockName = (args != null && args.length > 0 && !args[0].isEmpty())
                ? args[0]
                : "droid_ui_agent";
        DroidUiAgent agent = new DroidUiAgent(sockName);
        int code = agent.run();
        System.exit(code);
    }

    private DroidUiAgent(String socketName) {
        this.socketName = socketName;
    }

    private int run() {
        try {
            initSystemServices();
            initUiAutomation();
            startWatchdogThread();
            serverSocket = new LocalServerSocket(socketName);
            System.out.println("DROID_UI_AGENT_READY socket=" + socketName + " sdk=" + Build.VERSION.SDK_INT);
            System.out.flush();

            while (running.get()) {
                LocalSocket client;
                try {
                    client = serverSocket.accept();
                } catch (IOException e) {
                    if (!running.get()) {
                        break;
                    }
                    continue;
                }
                handleClient(client);
            }
            return 0;
        } catch (Throwable t) {
            System.err.println("DROID_UI_AGENT_FATAL: " + t);
            t.printStackTrace(System.err);
            return 1;
        } finally {
            cleanup();
        }
    }

    private void initUiAutomation() throws Exception {
        if (Looper.getMainLooper() == null) {
            Looper.prepareMainLooper();
        }
        uiThread = new HandlerThread("DroidUiAutomation");
        uiThread.start();

        Class<?> connCls = Class.forName("android.app.UiAutomationConnection");
        Object conn = connCls.getDeclaredConstructor().newInstance();
        Class<?> iConnCls = Class.forName("android.app.IUiAutomationConnection");
        Constructor<UiAutomation> ctor = UiAutomation.class.getDeclaredConstructor(Looper.class, iConnCls);
        ctor.setAccessible(true);
        uiAutomation = ctor.newInstance(uiThread.getLooper(), conn);

        try {
            Method connectWithFlags = UiAutomation.class.getDeclaredMethod("connect", int.class);
            connectWithFlags.setAccessible(true);
            connectWithFlags.invoke(uiAutomation, FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES);
        } catch (NoSuchMethodException e) {
            Method connectNoArgs = UiAutomation.class.getDeclaredMethod("connect");
            connectNoArgs.setAccessible(true);
            connectNoArgs.invoke(uiAutomation);
        }

        AccessibilityServiceInfo info = uiAutomation.getServiceInfo();
        if (info != null) {
            info.flags |= AccessibilityServiceInfo.FLAG_RETRIEVE_INTERACTIVE_WINDOWS
                    | AccessibilityServiceInfo.FLAG_REPORT_VIEW_IDS
                    | AccessibilityServiceInfo.FLAG_INCLUDE_NOT_IMPORTANT_VIEWS;
            info.eventTypes = AccessibilityEvent.TYPES_ALL_MASK;
            uiAutomation.setServiceInfo(info);
        }

        uiAutomation.setOnAccessibilityEventListener(new UiAutomation.OnAccessibilityEventListener() {
            @Override
            public void onAccessibilityEvent(AccessibilityEvent event) {
                if (event == null) {
                    return;
                }
                long now = SystemClock.uptimeMillis();
                int type = event.getEventType();
                CharSequence pkg = event.getPackageName();
                synchronized (eventLock) {
                    lastEventMs = now;
                    if (type == AccessibilityEvent.TYPE_WINDOW_CONTENT_CHANGED
                            || type == AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED
                            || type == AccessibilityEvent.TYPE_VIEW_TEXT_CHANGED
                            || type == AccessibilityEvent.TYPE_VIEW_SCROLLED) {
                        lastContentEventMs = now;
                    }
                    eventSeq++;
                    if (pkg != null) {
                        lastEventPkg = pkg.toString();
                    }
                    eventLock.notifyAll();
                }
            }
        });
    }

    private void initSystemServices() {
        try {
            Class<?> sm = Class.forName("android.os.ServiceManager");
            Method getService = sm.getDeclaredMethod("getService", String.class);

            IBinder powerBinder = (IBinder) getService.invoke(null, "power");
            if (powerBinder != null) {
                Class<?> stub = Class.forName("android.os.IPowerManager$Stub");
                powerService = stub.getDeclaredMethod("asInterface", IBinder.class).invoke(null, powerBinder);
                isInteractiveMethod = powerService.getClass().getMethod("isInteractive");
            }

            IBinder wmBinder = (IBinder) getService.invoke(null, "window");
            if (wmBinder != null) {
                Class<?> stub = Class.forName("android.view.IWindowManager$Stub");
                windowService = stub.getDeclaredMethod("asInterface", IBinder.class).invoke(null, wmBinder);
                isKeyguardLockedMethod = windowService.getClass().getMethod("isKeyguardLocked");
            }

            IBinder clipBinder = (IBinder) getService.invoke(null, "clipboard");
            if (clipBinder != null) {
                Class<?> stub = Class.forName("android.content.IClipboard$Stub");
                clipboardService = stub.getDeclaredMethod("asInterface", IBinder.class).invoke(null, clipBinder);
                for (Method m : clipboardService.getClass().getMethods()) {
                    if ("setPrimaryClip".equals(m.getName())) {
                        setPrimaryClipMethod = m;
                        break;
                    }
                }
            }

            // Direct InputManager.injectInputEvent(InputEvent, int mode) avoids UiAutomation's 10s waitForAnimations stall.
            try {
                Class<?> imCls = Class.forName("android.hardware.input.InputManager");
                Method getInst = imCls.getDeclaredMethod("getInstance");
                inputManager = getInst.invoke(null);
                inputInjectMethod = imCls.getMethod("injectInputEvent", android.view.InputEvent.class, int.class);
            } catch (Throwable ignored2) {
                inputManager = null;
                inputInjectMethod = null;
            }
        } catch (Throwable ignored) {
            // Best-effort only; individual RPCs fall back gracefully.
        }
    }

    private boolean injectEventFast(android.view.InputEvent ev) {
        if (inputManager != null && inputInjectMethod != null) {
            try {
                // INJECT_INPUT_EVENT_MODE_ASYNC = 0
                return Boolean.TRUE.equals(inputInjectMethod.invoke(inputManager, ev, 0));
            } catch (Throwable ignored) {
            }
        }
        try {
            Method m3 = UiAutomation.class.getDeclaredMethod(
                    "injectInputEvent", android.view.InputEvent.class, boolean.class, boolean.class);
            m3.setAccessible(true);
            return Boolean.TRUE.equals(m3.invoke(uiAutomation, ev, false, false));
        } catch (Throwable ignored) {
        }
        return uiAutomation.injectInputEvent(ev, false);
    }

    private void startWatchdogThread() {
        Thread t = new Thread(new Runnable() {
            @Override
            public void run() {
                while (running.get()) {
                    try {
                        Thread.sleep(500);
                    } catch (InterruptedException e) {
                        break;
                    }
                    if (!watchdogArmed.get()) {
                        continue;
                    }
                    long now = SystemClock.uptimeMillis();
                    long timeout = watchdogTimeoutMs.get();
                    boolean disconnectedTooLong = !clientConnected.get()
                            && clientDisconnectMs.get() > 0
                            && (now - clientDisconnectMs.get()) >= timeout;
                    boolean silentTooLong = clientConnected.get()
                            && (now - lastClientActivityMs.get()) >= Math.max(timeout * 4L, 15000L);
                    if (disconnectedTooLong || silentTooLong) {
                        String targetIme = watchdogIme.get();
                        watchdogArmed.set(false);
                        if (targetIme != null && !targetIme.isEmpty()) {
                            restoreImeOnDevice(targetIme);
                        }
                    }
                }
            }
        }, "ImeWatchdog");
        t.setDaemon(true);
        t.start();
    }

    private void restoreImeOnDevice(String targetIme) {
        try {
            Process p = new ProcessBuilder("/system/bin/ime", "set", targetIme).start();
            p.waitFor();
        } catch (Throwable ignored) {
        }
    }

    private void handleClient(LocalSocket client) {
        clientConnected.set(true);
        clientDisconnectMs.set(0L);
        lastClientActivityMs.set(SystemClock.uptimeMillis());
        try {
            BufferedReader reader = new BufferedReader(
                    new InputStreamReader(new BufferedInputStream(client.getInputStream()), StandardCharsets.UTF_8));
            BufferedOutputStream out = new BufferedOutputStream(client.getOutputStream(), 65536);

            String line;
            while (running.get() && (line = reader.readLine()) != null) {
                lastClientActivityMs.set(SystemClock.uptimeMillis());
                line = line.trim();
                if (line.isEmpty()) {
                    continue;
                }
                byte[] binaryPayload = null;
                JSONObject resp = new JSONObject();
                try {
                    JSONObject req = new JSONObject(line);
                    String cmd = req.optString("cmd", "");
                    switch (cmd) {
                        case "ping":
                            resp = handlePing();
                            break;
                        case "dump_tree":
                            resp = handleDumpTree(req);
                            break;
                        case "wait_quiet":
                            resp = handleWaitQuiet(req);
                            break;
                        case "device_state":
                            resp = handleDeviceState();
                            break;
                        case "set_text":
                            resp = handleSetText(req);
                            break;
                        case "paste_text":
                            resp = handlePasteText(req);
                            break;
                        case "tap":
                            resp = handleTap(req);
                            break;
                        case "drag":
                            resp = handleDrag(req);
                            break;
                        case "key":
                            resp = handleKey(req);
                            break;
                        case "screenshot": {
                            ScreenshotOut shot = handleScreenshot(req);
                            resp = shot.header;
                            binaryPayload = shot.bytes;
                            break;
                        }
                        case "arm_watchdog":
                            resp = handleArmWatchdog(req);
                            break;
                        case "disarm_watchdog":
                            watchdogArmed.set(false);
                            resp.put("ok", true);
                            break;
                        case "shutdown":
                            if (watchdogArmed.getAndSet(false)) {
                                String targetIme = watchdogIme.get();
                                if (targetIme != null && !targetIme.isEmpty()) {
                                    restoreImeOnDevice(targetIme);
                                }
                            }
                            resp.put("ok", true);
                            writeResponse(out, resp, null);
                            running.set(false);
                            return;
                        default:
                            resp.put("ok", false);
                            resp.put("error", "UNKNOWN_CMD");
                            resp.put("cmd", cmd);
                            break;
                    }
                } catch (Throwable t) {
                    resp = new JSONObject();
                    try {
                        resp.put("ok", false);
                        resp.put("error", t.getClass().getSimpleName());
                        resp.put("message", String.valueOf(t.getMessage()));
                    } catch (Exception ignored) {
                    }
                    binaryPayload = null;
                }
                writeResponse(out, resp, binaryPayload);
            }
        } catch (IOException ignored) {
        } finally {
            clientConnected.set(false);
            clientDisconnectMs.set(SystemClock.uptimeMillis());
            try {
                client.close();
            } catch (IOException ignored) {
            }
        }
    }

    private void writeResponse(OutputStream out, JSONObject resp, byte[] binaryPayload) throws IOException {
        byte[] header = (resp.toString() + "\n").getBytes(StandardCharsets.UTF_8);
        out.write(header);
        if (binaryPayload != null && binaryPayload.length > 0) {
            out.write(binaryPayload);
        }
        out.flush();
    }

    private JSONObject handlePing() throws Exception {
        long now = SystemClock.uptimeMillis();
        JSONObject r = new JSONObject();
        r.put("ok", true);
        r.put("version", PROTOCOL_VERSION);
        r.put("sdk", Build.VERSION.SDK_INT);
        r.put("uptime_ms", now - startMs);
        r.put("event_seq", eventSeq);
        r.put("last_event_age_ms", Math.max(0L, now - lastEventMs));
        r.put("last_content_age_ms", Math.max(0L, now - lastContentEventMs));
        r.put("last_event_pkg", lastEventPkg);
        return r;
    }

    private JSONObject handleArmWatchdog(JSONObject req) throws Exception {
        String ime = req.optString("restore_ime", "");
        long timeoutMs = req.optLong("timeout_ms", 3000L);
        if (timeoutMs < 500L) {
            timeoutMs = 500L;
        }
        watchdogIme.set(ime);
        watchdogTimeoutMs.set(timeoutMs);
        watchdogArmed.set(!ime.isEmpty());
        lastClientActivityMs.set(SystemClock.uptimeMillis());
        JSONObject r = new JSONObject();
        r.put("ok", true);
        r.put("armed", watchdogArmed.get());
        r.put("restore_ime", ime);
        r.put("timeout_ms", timeoutMs);
        return r;
    }

    private JSONObject handleDeviceState() throws Exception {
        JSONObject r = new JSONObject();
        r.put("ok", true);
        boolean interactive = true;
        if (powerService != null && isInteractiveMethod != null) {
            try {
                interactive = Boolean.TRUE.equals(isInteractiveMethod.invoke(powerService));
            } catch (Throwable ignored) {
            }
        }
        boolean locked = false;
        if (windowService != null && isKeyguardLockedMethod != null) {
            try {
                locked = Boolean.TRUE.equals(isKeyguardLockedMethod.invoke(windowService));
            } catch (Throwable ignored) {
            }
        }
        String fgPkg = "";
        boolean shadeOpen = false;
        boolean imeVisible = false;
        List<AccessibilityWindowInfo> windows = uiAutomation.getWindows();
        if (windows != null) {
            Rect tmp = new Rect();
            for (AccessibilityWindowInfo w : windows) {
                if (w == null) {
                    continue;
                }
                int type = w.getType();
                AccessibilityNodeInfo root = w.getRoot();
                String wPkg = (root != null && root.getPackageName() != null) ? root.getPackageName().toString() : "";
                w.getBoundsInScreen(tmp);
                if (type == AccessibilityWindowInfo.TYPE_INPUT_METHOD) {
                    if (tmp.height() > 120) {
                        imeVisible = true;
                    }
                } else if (type == AccessibilityWindowInfo.TYPE_SYSTEM) {
                    if ("com.android.systemui".equals(wPkg) && tmp.height() > 500) {
                        shadeOpen = true;
                    }
                } else if (type == AccessibilityWindowInfo.TYPE_APPLICATION) {
                    if (w.isActive() || w.isFocused() || fgPkg.isEmpty()) {
                        if (!wPkg.isEmpty()) {
                            fgPkg = wPkg;
                        }
                    }
                }
                if (root != null) {
                    root.recycle();
                }
            }
        }
        if (fgPkg.isEmpty()) {
            AccessibilityNodeInfo activeRoot = uiAutomation.getRootInActiveWindow();
            if (activeRoot != null) {
                if (activeRoot.getPackageName() != null) {
                    fgPkg = activeRoot.getPackageName().toString();
                }
                activeRoot.recycle();
            }
        }
        r.put("wakefulness", interactive ? "Awake" : "Asleep");
        r.put("interactive", interactive);
        r.put("locked", locked);
        r.put("foreground_package", fgPkg);
        r.put("notification_shade_open", !locked && shadeOpen);
        r.put("ime_visible", imeVisible);
        return r;
    }

    private JSONObject handleDumpTree(JSONObject req) throws Exception {
        long t0 = SystemClock.uptimeMillis();
        boolean allWindows = req.optBoolean("all_windows", false);
        JSONArray nodes = collectNodes(allWindows);
        JSONObject r = new JSONObject();
        r.put("ok", true);
        r.put("nodes", nodes);
        r.put("count", nodes.length());
        r.put("elapsed_ms", SystemClock.uptimeMillis() - t0);
        r.put("event_seq", eventSeq);
        r.put("last_content_age_ms", Math.max(0L, SystemClock.uptimeMillis() - lastContentEventMs));
        return r;
    }

    private JSONArray collectNodes(boolean allWindows) throws Exception {
        JSONArray out = new JSONArray();
        List<AccessibilityNodeInfo> roots = new ArrayList<>();
        if (allWindows) {
            List<AccessibilityWindowInfo> windows = uiAutomation.getWindows();
            if (windows != null) {
                for (AccessibilityWindowInfo w : windows) {
                    if (w == null) {
                        continue;
                    }
                    int type = w.getType();
                    if (type == AccessibilityWindowInfo.TYPE_APPLICATION
                            || type == AccessibilityWindowInfo.TYPE_SYSTEM) {
                        AccessibilityNodeInfo root = w.getRoot();
                        if (root != null) {
                            roots.add(root);
                        }
                    }
                }
            }
        }
        if (roots.isEmpty()) {
            AccessibilityNodeInfo root = uiAutomation.getRootInActiveWindow();
            if (root != null) {
                roots.add(root);
            }
        }
        Rect rect = new Rect();
        AtomicInteger counter = new AtomicInteger(0);
        for (AccessibilityNodeInfo root : roots) {
            try {
                traverseNode(root, out, rect, counter, 0);
            } finally {
                root.recycle();
            }
        }
        return out;
    }

    private void traverseNode(
            AccessibilityNodeInfo node,
            JSONArray out,
            Rect rect,
            AtomicInteger counter,
            int depth) throws Exception {
        if (node == null || depth > 80 || counter.get() >= 2500) {
            return;
        }
        if (!node.isVisibleToUser()) {
            return;
        }
        node.getBoundsInScreen(rect);
        int flags = 0;
        if (node.isClickable()) flags |= 1;
        if (node.isEnabled()) flags |= 2;
        if (node.isFocused()) flags |= 4;
        if (node.isScrollable()) flags |= 8;
        if (node.isPassword()) flags |= 16;
        if (node.isSelected()) flags |= 32;
        if (node.isChecked()) flags |= 64;
        if (node.isEditable()) flags |= 128;

        JSONArray item = new JSONArray();
        item.put(node.getClassName() != null ? node.getClassName().toString() : "");
        item.put(node.getPackageName() != null ? node.getPackageName().toString() : "");
        item.put(node.getViewIdResourceName() != null ? node.getViewIdResourceName() : "");
        item.put(node.getText() != null ? node.getText().toString() : "");
        item.put(node.getContentDescription() != null ? node.getContentDescription().toString() : "");
        JSONArray b = new JSONArray();
        b.put(rect.left);
        b.put(rect.top);
        b.put(rect.right);
        b.put(rect.bottom);
        item.put(b);
        item.put(flags);
        out.put(item);
        counter.incrementAndGet();

        int childCount = node.getChildCount();
        for (int i = 0; i < childCount; i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child != null) {
                try {
                    traverseNode(child, out, rect, counter, depth + 1);
                } finally {
                    child.recycle();
                }
            }
        }
    }

    private JSONObject handleWaitQuiet(JSONObject req) throws Exception {
        long quietMs = Math.max(100L, req.optLong("quiet_ms", 700L));
        long timeoutMs = Math.max(quietMs, req.optLong("timeout_ms", 10000L));
        long minWaitMs = Math.max(0L, req.optLong("min_wait_ms", 0L));
        boolean includeTree = req.optBoolean("include_tree", true);

        long start = SystemClock.uptimeMillis();
        if (minWaitMs > 0) {
            Thread.sleep(Math.min(minWaitMs, timeoutMs));
        }

        boolean quiet = false;
        synchronized (eventLock) {
            while (true) {
                long now = SystemClock.uptimeMillis();
                long elapsed = now - start;
                long quietFor = now - lastContentEventMs;
                if (quietFor >= quietMs) {
                    quiet = true;
                    break;
                }
                long remaining = timeoutMs - elapsed;
                if (remaining <= 0) {
                    break;
                }
                long waitStep = Math.min(remaining, quietMs - quietFor);
                eventLock.wait(Math.max(10L, waitStep));
            }
        }

        long now = SystemClock.uptimeMillis();
        JSONObject r = new JSONObject();
        r.put("ok", true);
        r.put("quiet", quiet);
        r.put("elapsed_ms", now - start);
        r.put("event_seq", eventSeq);
        r.put("last_content_age_ms", Math.max(0L, now - lastContentEventMs));
        if (includeTree) {
            JSONArray nodes = collectNodes(false);
            r.put("nodes", nodes);
            r.put("count", nodes.length());
        }
        return r;
    }

    private AccessibilityNodeInfo findEditableTarget(AccessibilityNodeInfo root, int[] targetBounds) {
        if (root == null) {
            return null;
        }
        List<AccessibilityNodeInfo> editables = new ArrayList<>();
        collectEditableNodes(root, editables, 0);
        AccessibilityNodeInfo best = null;
        long bestDist = Long.MAX_VALUE;
        Rect rect = new Rect();
        int tx = targetBounds != null ? (targetBounds[0] + targetBounds[2]) / 2 : -1;
        int ty = targetBounds != null ? (targetBounds[1] + targetBounds[3]) / 2 : -1;

        for (AccessibilityNodeInfo n : editables) {
            n.getBoundsInScreen(rect);
            if (targetBounds != null) {
                int cx = (rect.left + rect.right) / 2;
                int cy = (rect.top + rect.bottom) / 2;
                long dist = (long) (cx - tx) * (cx - tx) + (long) (cy - ty) * (cy - ty);
                if (dist < bestDist) {
                    bestDist = dist;
                    best = n;
                }
            } else if (n.isFocused()) {
                best = n;
                break;
            } else if (best == null) {
                best = n;
            }
        }

        for (AccessibilityNodeInfo n : editables) {
            if (n != best) {
                n.recycle();
            }
        }
        return best;
    }

    private void collectEditableNodes(AccessibilityNodeInfo node, List<AccessibilityNodeInfo> out, int depth) {
        if (node == null || depth > 80) {
            return;
        }
        if (!node.isVisibleToUser()) {
            return;
        }
        CharSequence cls = node.getClassName();
        boolean isEdit = node.isEditable() || (cls != null && cls.toString().contains("EditText"));
        if (isEdit && !node.isPassword()) {
            out.add(AccessibilityNodeInfo.obtain(node));
        }
        int childCount = node.getChildCount();
        for (int i = 0; i < childCount; i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child != null) {
                try {
                    collectEditableNodes(child, out, depth + 1);
                } finally {
                    child.recycle();
                }
            }
        }
    }

    private int[] parseBoundsArg(JSONObject req) {
        JSONArray arr = req.optJSONArray("bounds");
        if (arr == null || arr.length() != 4) {
            return null;
        }
        return new int[]{arr.optInt(0), arr.optInt(1), arr.optInt(2), arr.optInt(3)};
    }

    private JSONObject handleSetText(JSONObject req) throws Exception {
        String text = req.optString("text", "");
        int[] targetBounds = parseBoundsArg(req);
        boolean includeTree = req.optBoolean("include_tree", false);

        AccessibilityNodeInfo root = uiAutomation.getRootInActiveWindow();
        JSONObject r = new JSONObject();
        if (root == null) {
            r.put("ok", false);
            r.put("error", "NO_ACTIVE_ROOT");
            return r;
        }
        AccessibilityNodeInfo target = null;
        try {
            target = findEditableTarget(root, targetBounds);
            if (target == null) {
                r.put("ok", false);
                r.put("error", "EDIT_TARGET_NOT_FOUND");
                return r;
            }
            target.performAction(AccessibilityNodeInfo.ACTION_FOCUS);
            Bundle args = new Bundle();
            args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text);
            boolean applied = target.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args);
            Thread.sleep(60);
            target.refresh();
            String landed = target.getText() != null ? target.getText().toString() : "";
            r.put("ok", applied);
            r.put("applied", applied);
            r.put("landed_text", landed);
            r.put("focused", target.isFocused());
        } finally {
            if (target != null) {
                target.recycle();
            }
            root.recycle();
        }
        if (includeTree) {
            r.put("nodes", collectNodes(false));
        }
        return r;
    }

    private JSONObject handlePasteText(JSONObject req) throws Exception {
        String text = req.optString("text", "");
        int[] targetBounds = parseBoundsArg(req);
        boolean includeTree = req.optBoolean("include_tree", false);

        JSONObject r = new JSONObject();
        if (clipboardService == null || setPrimaryClipMethod == null) {
            r.put("ok", false);
            r.put("error", "CLIPBOARD_UNAVAILABLE");
            return r;
        }
        android.content.ClipData clip = android.content.ClipData.newPlainText("droid_hands", text);
        Class<?>[] pTypes = setPrimaryClipMethod.getParameterTypes();
        Object[] args = new Object[pTypes.length];
        args[0] = clip;
        for (int i = 1; i < pTypes.length; i++) {
            Class<?> pt = pTypes[i];
            if (pt == String.class) {
                args[i] = (i == 1) ? "com.android.shell" : null;
            } else if (pt == int.class) {
                args[i] = 0;
            } else {
                args[i] = null;
            }
        }
        setPrimaryClipMethod.invoke(clipboardService, args);

        if (targetBounds != null) {
            int cx = (targetBounds[0] + targetBounds[2]) / 2;
            int cy = (targetBounds[1] + targetBounds[3]) / 2;
            injectTapInternal(cx, cy);
            Thread.sleep(100);
        }
        injectKeyInternal(KeyEvent.KEYCODE_PASTE);
        Thread.sleep(100);
        r.put("ok", true);
        if (includeTree) {
            r.put("nodes", collectNodes(false));
        }
        return r;
    }

    private JSONObject handleTap(JSONObject req) throws Exception {
        float x = (float) req.getDouble("x");
        float y = (float) req.getDouble("y");
        boolean ok = injectTapInternal(x, y);
        JSONObject r = new JSONObject();
        r.put("ok", ok);
        return r;
    }

    private boolean injectTapInternal(float x, float y) throws InterruptedException {
        long downTime = SystemClock.uptimeMillis();
        MotionEvent down = MotionEvent.obtain(downTime, downTime, MotionEvent.ACTION_DOWN, x, y, 0);
        down.setSource(InputDevice.SOURCE_TOUCHSCREEN);
        boolean ok1 = injectEventFast(down);
        down.recycle();

        Thread.sleep(25);
        long upTime = SystemClock.uptimeMillis();
        MotionEvent up = MotionEvent.obtain(downTime, upTime, MotionEvent.ACTION_UP, x, y, 0);
        up.setSource(InputDevice.SOURCE_TOUCHSCREEN);
        boolean ok2 = injectEventFast(up);
        up.recycle();
        return ok1 && ok2;
    }

    private JSONObject handleDrag(JSONObject req) throws Exception {
        float x1 = (float) req.getDouble("x1");
        float y1 = (float) req.getDouble("y1");
        float x2 = (float) req.getDouble("x2");
        float y2 = (float) req.getDouble("y2");
        int moveMs = Math.max(40, req.optInt("move_ms", 180));
        int holdMs = Math.max(0, req.optInt("hold_ms", 55));
        int steps = Math.max(4, req.optInt("steps", 18));

        long t0 = SystemClock.uptimeMillis();
        MotionEvent down = MotionEvent.obtain(t0, t0, MotionEvent.ACTION_DOWN, x1, y1, 0);
        down.setSource(InputDevice.SOURCE_TOUCHSCREEN);
        boolean ok = injectEventFast(down);
        down.recycle();

        long stepSleep = Math.max(4L, moveMs / steps);
        for (int i = 1; i <= steps; i++) {
            float frac = (float) i / (float) steps;
            float cx = x1 + (x2 - x1) * frac;
            float cy = y1 + (y2 - y1) * frac;
            Thread.sleep(stepSleep);
            long now = SystemClock.uptimeMillis();
            MotionEvent move = MotionEvent.obtain(t0, now, MotionEvent.ACTION_MOVE, cx, cy, 0);
            move.setSource(InputDevice.SOURCE_TOUCHSCREEN);
            ok = injectEventFast(move) && ok;
            move.recycle();
        }

        // Zero-velocity settle hold before ACTION_UP eliminates MIUI OverScroller fling inertia.
        if (holdMs > 0) {
            int holdTicks = Math.max(1, holdMs / 20);
            long tickSleep = Math.max(10L, holdMs / holdTicks);
            for (int i = 0; i < holdTicks; i++) {
                Thread.sleep(tickSleep);
                long now = SystemClock.uptimeMillis();
                MotionEvent hold = MotionEvent.obtain(t0, now, MotionEvent.ACTION_MOVE, x2, y2, 0);
                hold.setSource(InputDevice.SOURCE_TOUCHSCREEN);
                ok = injectEventFast(hold) && ok;
                hold.recycle();
            }
        }

        long upTime = SystemClock.uptimeMillis();
        MotionEvent up = MotionEvent.obtain(t0, upTime, MotionEvent.ACTION_UP, x2, y2, 0);
        up.setSource(InputDevice.SOURCE_TOUCHSCREEN);
        ok = injectEventFast(up) && ok;
        up.recycle();

        JSONObject r = new JSONObject();
        r.put("ok", ok);
        r.put("elapsed_ms", SystemClock.uptimeMillis() - t0);
        return r;
    }

    private JSONObject handleKey(JSONObject req) throws Exception {
        int keycode = req.getInt("keycode");
        boolean ok = injectKeyInternal(keycode);
        JSONObject r = new JSONObject();
        r.put("ok", ok);
        return r;
    }

    private boolean injectKeyInternal(int keycode) {
        long now = SystemClock.uptimeMillis();
        KeyEvent down = new KeyEvent(now, now, KeyEvent.ACTION_DOWN, keycode, 0, 0,
                KeyCharacterMap.VIRTUAL_KEYBOARD, 0, 0, InputDevice.SOURCE_KEYBOARD);
        KeyEvent up = new KeyEvent(now, now + 10, KeyEvent.ACTION_UP, keycode, 0, 0,
                KeyCharacterMap.VIRTUAL_KEYBOARD, 0, 0, InputDevice.SOURCE_KEYBOARD);
        boolean ok1 = injectEventFast(down);
        boolean ok2 = injectEventFast(up);
        return ok1 && ok2;
    }

    private static final class ScreenshotOut {
        final JSONObject header;
        final byte[] bytes;

        ScreenshotOut(JSONObject header, byte[] bytes) {
            this.header = header;
            this.bytes = bytes;
        }
    }

    private ScreenshotOut handleScreenshot(JSONObject req) throws Exception {
        long t0 = SystemClock.uptimeMillis();
        int cropTop = Math.max(0, req.optInt("crop_top", 0));
        int cropBottom = Math.max(0, req.optInt("crop_bottom", 0));
        String fmt = req.optString("format", "webp_lossless");
        String prevHash = req.optString("prev_hash", "");

        Bitmap full = uiAutomation.takeScreenshot();
        if (full == null) {
            JSONObject err = new JSONObject();
            err.put("ok", false);
            err.put("error", "SCREENSHOT_NULL");
            return new ScreenshotOut(err, null);
        }
        long tCap = SystemClock.uptimeMillis();

        Bitmap swFull = null;
        Bitmap cropped = null;
        try {
            int fullW = full.getWidth();
            int fullH = full.getHeight();
            int yStart = Math.min(cropTop, fullH - 1);
            int ch = Math.max(1, fullH - yStart - cropBottom);
            Bitmap src = full;
            if (full.getConfig() != Bitmap.Config.ARGB_8888) {
                swFull = full.copy(Bitmap.Config.ARGB_8888, false);
                src = swFull;
            }
            Bitmap working = src;
            if (yStart > 0 || ch < fullH) {
                cropped = Bitmap.createBitmap(src, 0, yStart, fullW, ch);
                working = cropped;
            }
            int w = working.getWidth();
            int h = working.getHeight();

            // Fast native CRC32 over content band (immune to status-bar clock/battery ticks).
            int hashTop = Math.max(0, req.optInt("hash_top", 0));
            int hashBottom = Math.max(0, req.optInt("hash_bottom", 0));
            ByteBuffer buf = ByteBuffer.allocate(working.getByteCount());
            working.copyPixelsToBuffer(buf);
            byte[] rawPixels = buf.array();
            int rowBytes = w * 4;
            int hStartRow = Math.min(hashTop, Math.max(0, h - 1));
            int hEndRow = Math.max(hStartRow + 1, h - hashBottom);
            int off = hStartRow * rowBytes;
            int len = Math.max(0, Math.min(rawPixels.length - off, (hEndRow - hStartRow) * rowBytes));
            CRC32 crc = new CRC32();
            crc.update(rawPixels, off, len);
            String hash = Long.toHexString(crc.getValue()) + ":" + len;

            JSONObject hdr = new JSONObject();
            hdr.put("ok", true);
            hdr.put("full_width", fullW);
            hdr.put("full_height", fullH);
            hdr.put("width", w);
            hdr.put("height", h);
            hdr.put("crop_top", yStart);
            hdr.put("crop_bottom", fullH - yStart - h);
            hdr.put("hash", hash);
            hdr.put("capture_ms", tCap - t0);

            if (!prevHash.isEmpty() && prevHash.equals(hash)) {
                hdr.put("unchanged", true);
                hdr.put("format", fmt);
                hdr.put("bytes", 0);
                hdr.put("encode_ms", 0);
                hdr.put("total_ms", SystemClock.uptimeMillis() - t0);
                return new ScreenshotOut(hdr, null);
            }

            long tEnc0 = SystemClock.uptimeMillis();
            byte[] encoded;
            if ("deflate1".equals(fmt)) {
                encoded = deflateFast(rawPixels);
            } else if ("png".equals(fmt)) {
                ByteArrayOutputStream baos = new ByteArrayOutputStream(262144);
                working.compress(Bitmap.CompressFormat.PNG, 100, baos);
                encoded = baos.toByteArray();
            } else {
                // Default: lossless WebP (API 30+, native libwebp on device; 3-5x smaller than PNG)
                ByteArrayOutputStream baos = new ByteArrayOutputStream(131072);
                if (Build.VERSION.SDK_INT >= 30) {
                    working.compress(Bitmap.CompressFormat.WEBP_LOSSLESS, 0, baos);
                    fmt = "webp_lossless";
                } else {
                    working.compress(Bitmap.CompressFormat.PNG, 100, baos);
                    fmt = "png";
                }
                encoded = baos.toByteArray();
            }
            long tEnd = SystemClock.uptimeMillis();
            hdr.put("unchanged", false);
            hdr.put("format", fmt);
            hdr.put("bytes", encoded.length);
            hdr.put("encode_ms", tEnd - tEnc0);
            hdr.put("total_ms", tEnd - t0);
            return new ScreenshotOut(hdr, encoded);
        } finally {
            if (cropped != null) {
                cropped.recycle();
            }
            if (swFull != null) {
                swFull.recycle();
            }
            full.recycle();
        }
    }

    private static byte[] deflateFast(byte[] input) {
        Deflater deflater = new Deflater(Deflater.BEST_SPEED);
        try {
            deflater.setInput(input);
            deflater.finish();
            ByteArrayOutputStream baos = new ByteArrayOutputStream(input.length / 8);
            byte[] buf = new byte[32768];
            while (!deflater.finished()) {
                int n = deflater.deflate(buf);
                if (n <= 0) {
                    break;
                }
                baos.write(buf, 0, n);
            }
            return baos.toByteArray();
        } finally {
            deflater.end();
        }
    }

    private void cleanup() {
        running.set(false);
        if (serverSocket != null) {
            try {
                serverSocket.close();
            } catch (IOException ignored) {
            }
        }
        if (uiAutomation != null) {
            try {
                Method disconnect = UiAutomation.class.getDeclaredMethod("disconnect");
                disconnect.setAccessible(true);
                disconnect.invoke(uiAutomation);
            } catch (Throwable ignored) {
            }
        }
        if (uiThread != null) {
            uiThread.quitSafely();
        }
    }
}
