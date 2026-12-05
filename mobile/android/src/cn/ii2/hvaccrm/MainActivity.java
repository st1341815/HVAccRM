package cn.ii2.hvaccrm;

import android.app.Activity;
import android.app.AlertDialog;
import android.app.DownloadManager;
import android.content.ClipData;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.ColorStateList;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.RectF;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.net.ConnectivityManager;
import android.net.NetworkInfo;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.provider.MediaStore;
import android.text.TextUtils;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.ViewTreeObserver;
import android.view.WindowManager;
import android.webkit.CookieManager;
import android.webkit.URLUtil;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.PopupMenu;
import android.widget.ProgressBar;
import android.widget.TextView;
import android.widget.Toast;

import java.io.File;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.Locale;

/**
 * HVAccRM 移动端主界面。
 *
 * 设计取向：不重写业务前端，用系统 WebView 承载现有服务端渲染页面（已具备手机响应式），
 * 把「网页在手机浏览器里差的那一口气」用原生补上：
 *   1. 拍照/相册上传（<input type=file> 走 onShowFileChooser）
 *   2. 文件下载（合同/报表导出）交给 DownloadManager，并带上 Cookie
 *   3. 返回键按页面历史退，到底再按两次才退出
 *   4. 断网/服务不可达时落到本地离线页，可一键重试或改地址
 *   5. 悬浮球提供刷新 / 改服务器 / 清缓存 / 关于
 */
public class MainActivity extends Activity {

    private static final int REQ_FILE = 1001;
    private static final int REQ_SETTINGS = 1002;

    private WebView web;
    private ProgressBar bar;
    private TextView fab;
    private ValueCallback<Uri[]> filePathCallback;
    private Uri cameraOutUri;
    private String serverUrl;
    /** 安全入口字符串（服务端「系统 → 安全入口」），空 = 服务端没开门牌。 */
    private String gateEntry;
    /** 手机端 API Key（服务端「系统 → 移动端」生成）。有它就永不需要短信验证码。 */
    private String apiKey;
    /** 上一次自动重换会话的时间戳（节流：服务端连续 401 时不要连环打）。 */
    private long lastReloginAt = 0;
    /** 「Key 失效」弹窗只弹一次，别每次页面加载都来一遍。 */
    private boolean keyWarned = false;
    /** 连续自动重登次数：用来兜住「Key 换到了 Cookie 但服务端不认」这种死循环。 */
    private int reloginTries = 0;
    private long lastBackPressedAt = 0;

    /** 系统栏 inset（px）：Android 15 强制 edge-to-edge，内容必须自己让位。 */
    private int insetsLeft = 0;
    private int insetsTop = 0;
    private int insetsRight = 0;
    private int insetsBottom = 0;
    private boolean fabPlaced = false;
    /** 404 提示节流，避免每个子资源都弹一次。 */
    private long gateHintAt = 0;

    // ---- 启动加载层：WebView 拿到首字节前整屏只有 root 的深墨色，用户会以为死机 ----
    private FrameLayout root;
    private FrameLayout loading;
    /** 加载阶段：0 初始化壳 / 1 连服务器 / 2 收页面。文案由「阶段 + 总时长」共同决定。 */
    private static final int PHASE_BOOT = 0;
    private static final int PHASE_CONNECT = 1;
    private static final int PHASE_PAGE = 2;
    private int loadPhase = PHASE_BOOT;
    private long loadShownAt = 0;
    private TextView loadTitle;
    private TextView loadAddr;
    private TextView loadSecs;
    private View loadBarFill;
    private long loadStartAt = 0;

    private final Handler ui = new Handler(Looper.getMainLooper());
    private final Runnable dimFab = new Runnable() {
        @Override public void run() { if (fab != null) fab.setAlpha(0.35f); }
    };

    // ---------------------------------------------------------------- 生命周期

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        // Prefs 只是两次 SharedPreferences 读，很快 —— 提前取出来，加载层才好显示「连的是哪儿」。
        gateEntry = Prefs.getGateOrNull(this);
        apiKey = Prefs.getApiKeyOrNull(this);
        String saved = Prefs.getServerOrNull(this);
        serverUrl = (saved == null) ? Prefs.DEFAULT_SERVER : saved;
        final boolean firstRun = (saved == null);

        // ---- 第一阶段：只把加载层推上屏 ----
        // 这一步必须极轻。WebView 首次初始化（加载 WebView provider）在主线程上能吃掉好几秒，
        // 那几秒里如果屏幕上只有 root 的深墨色，用户看到的就是「开屏黑屏」。
        buildShell();
        resetLoadTimer();
        showLoading();

        // ---- 第二阶段：等第一帧真正画完，再去建 WebView ----
        loading.getViewTreeObserver().addOnPreDrawListener(new ViewTreeObserver.OnPreDrawListener() {
            @Override public boolean onPreDraw() {
                loading.getViewTreeObserver().removeOnPreDrawListener(this);
                loading.post(new Runnable() {
                    @Override public void run() { initWeb(firstRun); }
                });
                return true;
            }
        });
    }

    /** WebView 的重活都在这儿：首次初始化、配置、发起加载。调用时加载层已经在屏幕上了。 */
    private void initWeb(boolean firstRun) {
        buildWeb();
        configureWeb();
        loadPhase = PHASE_CONNECT;

        if (firstRun) {
            // 首次启动：先给个本地欢迎页，同时把用户推到设置界面填地址
            web.loadUrl("file:///android_asset/welcome.html");
            hideLoading();
            openSettings();
        } else {
            startWithSession();
        }
        cleanOldCameraFiles();
    }

    /** 窗口重新拿到焦点时把焦点还给 WebView（从设置页/相册选择器返回后同样生效）。 */
    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus && web != null && !web.hasFocus()) {
            web.requestFocus();
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        // 从设置页/相册/系统对话框回来时把读秒续上，否则秒数会停在离开那一刻
        if (loading != null && loading.getVisibility() == View.VISIBLE) {
            ui.removeCallbacks(loadTicker);
            ui.postDelayed(loadTicker, 100);
        }
    }

    @Override
    protected void onPause() {
        super.onPause();
        ui.removeCallbacks(loadTicker); // 后台别空转读秒
        CookieManager.getInstance().flush(); // 确认登录 Cookie 落盘，避免杀进程后掉登录
    }

    @Override
    protected void onDestroy() {
        ui.removeCallbacksAndMessages(null);
        if (web != null) {
            web.setWebChromeClient(null);
            web.destroy();
        }
        super.onDestroy();
    }

    // ---------------------------------------------------------------- UI 搭建

    private int dp(float v) {
        return (int) (v * getResources().getDisplayMetrics().density + 0.5f);
    }

    // ---------------------------------------------------------------- 启动加载层

    /**
     * 读秒 + 分级文案。
     *
     * WebView 从「按下图标」到「看到首屏」之间可能空好几秒，这段时间屏幕上只有 root 的
     * 深墨色 —— 用户分不清是在加载、卡住、还是已经崩了。这里把「在做什么」和「已经等了
     * 多久」摊开写出来，并用文案阈值把「慢」和「坏」区分开：3 秒内不说话，8 秒提示慢，
     * 20 秒直接让他去查服务器。
     */
    private final Runnable loadTicker = new Runnable() {
        @Override public void run() {
            if (loading == null || loading.getVisibility() != View.VISIBLE) return;
            long ms = SystemClock.elapsedRealtime() - loadStartAt;
            loadSecs.setText(String.format(Locale.US, "%.1f 秒", ms / 1000f));
            // 文案按「总等待时长」分级 —— 用户关心的是从点图标到现在过了多久，
            // 而不是「初始化花了 3 秒、连接花了 2 秒」这种分阶段账。
            if (ms >= 20000) {
                loadTitle.setText("连不上，检查服务器或网络");
            } else if (ms >= 10000) {
                loadTitle.setText("网络较慢，还在等…");
            } else if (loadPhase == PHASE_PAGE) {
                loadTitle.setText("正在打开页面…");
            } else if (loadPhase == PHASE_CONNECT) {
                loadTitle.setText("正在连接服务器…");
            } else {
                loadTitle.setText("正在启动…");
            }
            ui.postDelayed(this, 100);
        }
    };

    /** 把计时归零。只在「真正开始一轮等待」时调用（开机、重试），切阶段不重置。 */
    private void resetLoadTimer() {
        loadStartAt = SystemClock.elapsedRealtime();
        loadShownAt = loadStartAt;
    }

    private void showLoading() {
        if (loading == null) return;
        // 每次「从隐藏转显示」都算一次新的等待：秒表归零，最小显示时长重新计。
        // 否则第二页起 loadShownAt 还是上次的值，hideLoading 的 450ms 保护会失效、加载层闪一下就没。
        if (loading.getVisibility() != View.VISIBLE) resetLoadTimer();
        loadAddr.setText(serverUrl == null ? "" : serverUrl);
        loadSecs.setText("0.0 秒");
        if (loadBarFill != null) loadBarFill.setScaleX(0f);
        loading.animate().cancel();
        loading.setAlpha(1f);
        loading.setVisibility(View.VISIBLE);
        ui.removeCallbacks(loadTicker);
        ui.postDelayed(loadTicker, 100);
    }

    private void hideLoading() {
        if (loading == null || loading.getVisibility() != View.VISIBLE) return;
        ui.removeCallbacks(loadTicker);
        // 至少完整显示 450ms。否则「闪一下就没」看着像界面抽搐，还不如不给。
        long delay = Math.max(0L, 450L - (SystemClock.elapsedRealtime() - loadShownAt));
        ui.postDelayed(new Runnable() {
            @Override public void run() {
                if (loading == null || loading.getVisibility() != View.VISIBLE) return;
                loading.animate().cancel();
                loading.animate().alpha(0f).setDuration(200).withEndAction(new Runnable() {
                    @Override public void run() {
                        if (loading != null) loading.setVisibility(View.GONE);
                    }
                }).start();
            }
        }, delay);
    }

    private FrameLayout buildLoading() {
        loading = new FrameLayout(this);
        loading.setBackgroundColor(0xFF353A41);
        loading.setClickable(true);   // 吃掉点击，否则会穿透到下面的 WebView
        // 注意：这里**不要**设 GONE —— 加载层是启动期的门面，开机第一帧就该在屏幕上。

        LinearLayout col = new LinearLayout(this);
        col.setOrientation(LinearLayout.VERTICAL);
        col.setGravity(Gravity.CENTER_HORIZONTAL);

        col.addView(new DuctMark(this), new LinearLayout.LayoutParams(dp(72), dp(72)));

        loadTitle = new TextView(this);
        loadTitle.setText("正在连接…");
        loadTitle.setTextSize(15);
        loadTitle.setTextColor(0xFFF7F5F1);
        loadTitle.setGravity(Gravity.CENTER);
        loadTitle.setSingleLine(true);
        loadTitle.setLetterSpacing(0.03f);
        LinearLayout.LayoutParams tlp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        tlp.topMargin = dp(28);
        col.addView(loadTitle, tlp);

        loadAddr = new TextView(this);
        loadAddr.setTextSize(11);
        loadAddr.setTextColor(0xFF9AA4AD);
        loadAddr.setGravity(Gravity.CENTER);
        loadAddr.setSingleLine(true);
        loadAddr.setEllipsize(TextUtils.TruncateAt.MIDDLE);
        loadAddr.setTypeface(Typeface.MONOSPACE);   // 等宽：l/1/0/O 不念错
        LinearLayout.LayoutParams alp = new LinearLayout.LayoutParams(
                dp(240), ViewGroup.LayoutParams.WRAP_CONTENT);
        alp.topMargin = dp(8);
        col.addView(loadAddr, alp);

        // 细进度条：轨道 + 填充两层，靠 scaleX 表示百分比。
        // 不用系统 horizontal ProgressBar —— 它的最小高度压不到 3dp，会撑成一条粗杠。
        FrameLayout track = new FrameLayout(this);
        GradientDrawable tgb = new GradientDrawable();
        tgb.setCornerRadius(dp(2));
        tgb.setColor(0x33FFFFFF);
        track.setBackground(tgb);
        loadBarFill = new View(this);
        GradientDrawable fgb = new GradientDrawable();
        fgb.setCornerRadius(dp(2));
        fgb.setColor(0xFF8C7A66);
        loadBarFill.setBackground(fgb);
        loadBarFill.setPivotX(0f);
        loadBarFill.setScaleX(0f);
        track.addView(loadBarFill, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        LinearLayout.LayoutParams blp = new LinearLayout.LayoutParams(dp(168), dp(3));
        blp.topMargin = dp(22);
        col.addView(track, blp);

        loadSecs = new TextView(this);
        loadSecs.setText("0.0 秒");
        loadSecs.setTextSize(11);
        loadSecs.setTextColor(0xFF8C7A66);
        loadSecs.setGravity(Gravity.CENTER);
        loadSecs.setSingleLine(true);
        LinearLayout.LayoutParams slp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        slp.topMargin = dp(10);
        col.addView(loadSecs, slp);

        FrameLayout.LayoutParams clp = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        clp.gravity = Gravity.CENTER;
        loading.addView(col, clp);
        return loading;
    }

    /**
     * 品牌弯管标记：24 单位网格描边路径，与设计规格 A.6 图标 1 同源。
     * 用 Canvas 画而非放图片 —— 一个路径在任意 dp 下都能保持线宽比例，也不用加资源文件。
     */
    private static class DuctMark extends View {
        private final Paint p = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Path path = new Path();

        DuctMark(Context c) { super(c); }

        @Override protected void onDraw(Canvas cv) {
            float s = Math.min(getWidth(), getHeight());
            float pad = s * 0.13f;
            float u = (s - pad * 2) / 24f;
            cv.translate(pad, pad);
            p.setStyle(Paint.Style.STROKE);
            p.setStrokeWidth(u * 2.4f);
            p.setStrokeCap(Paint.Cap.ROUND);
            p.setStrokeJoin(Paint.Join.ROUND);
            p.setColor(0xFFEFEBE3);
            path.reset();
            path.moveTo(u * 4.5f, u * 20f);
            path.lineTo(u * 4.5f, u * 10.5f);
            path.arcTo(new RectF(u * 4.5f, u * 4.5f, u * 16.5f, u * 16.5f), 180f, 90f, false);
            path.lineTo(u * 20f, u * 4.5f);
            cv.drawPath(path, p);
        }
    }

    /** 第一阶段：根容器 + 加载层。只创建纯 View，绝不碰 WebView。 */
    private void buildShell() {
        root = new FrameLayout(this);
        // 深色底：edge-to-edge 后状态栏/手势条区域露出这个颜色，配主题里的白色系统图标
        root.setBackgroundColor(0xFF353A41);

        loading = buildLoading();
        root.addView(loading, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        setContentView(root);
        EdgeToEdge.apply(root, new EdgeToEdge.OnInsets() {
            @Override public void onInsets(int l, int t, int r, int b) {
                applySystemInsets(l, t, r, b);
            }
        });
    }

    /** 第二阶段：WebView + 进度条 + 悬浮球，都压在加载层下面。 */
    private void buildWeb() {
        web = new WebView(this);
        root.addView(web, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        bar = new ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal);
        bar.setMax(100);
        bar.setProgressTintList(ColorStateList.valueOf(0xFF8C7A66));
        bar.setBackgroundColor(Color.TRANSPARENT);
        bar.setVisibility(View.GONE);
        FrameLayout.LayoutParams blp = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(3));
        blp.gravity = Gravity.TOP;
        root.addView(bar, blp);

        fab = new TextView(this);
        fab.setText("≡");
        fab.setTextSize(20);
        fab.setTextColor(Color.WHITE);
        fab.setGravity(Gravity.CENTER);
        GradientDrawable bg = new GradientDrawable();
        bg.setShape(GradientDrawable.OVAL);
        bg.setColor(0xFF353A41);
        fab.setBackground(bg);
        fab.setAlpha(0.85f);
        fab.setElevation(dp(6));
        FrameLayout.LayoutParams flp = new FrameLayout.LayoutParams(dp(44), dp(44));
        flp.gravity = Gravity.TOP | Gravity.START;
        flp.leftMargin = dp(8);
        flp.topMargin = dp(120);
        root.addView(fab, flp);
        setupFab();

        // 这三个是后加进来的，会盖在加载层上面 —— 把加载层拎回最前
        loading.bringToFront();
        // inset 回调很可能在我们建 WebView 之前就跑完了，这里补一次，否则网页会顶到状态栏底下
        applySystemInsets(insetsLeft, insetsTop, insetsRight, insetsBottom);
    }

    /** 把系统栏尺寸落到各子控件上：网页留白、进度条下移、悬浮球避开状态栏。 */
    private void applySystemInsets(int l, int t, int r, int b) {
        insetsLeft = l;
        insetsTop = t;
        insetsRight = r;
        insetsBottom = b;

        // 用 margin 而不是 padding：WebView 会用自己的背景把 padding 区域涂掉，
        // 只有缩小它的 frame 才能让 root 的深色透出来，白色系统图标才看得见。
        if (web != null) {
            FrameLayout.LayoutParams p = (FrameLayout.LayoutParams) web.getLayoutParams();
            p.leftMargin = l;
            p.topMargin = t;
            p.rightMargin = r;
            p.bottomMargin = b;
            web.setLayoutParams(p);
        }

        if (bar != null) {
            FrameLayout.LayoutParams p = (FrameLayout.LayoutParams) bar.getLayoutParams();
            p.topMargin = t;
            bar.setLayoutParams(p);
        }

        if (loading != null) {
            // 加载层自身全屏铺满（深色要顶到状态栏），只给内部内容让出安全区
            loading.setPadding(l, t, r, b);
        }

        if (fab != null && !fabPlaced) {
            // 只摆一次；之后位置归用户拖动
            FrameLayout.LayoutParams p = (FrameLayout.LayoutParams) fab.getLayoutParams();
            p.topMargin = t + dp(56);
            fab.setLayoutParams(p);
            fabPlaced = true;
        }
    }

    /** 悬浮球：可拖动，轻点弹菜单，静止 4 秒后变淡免得挡内容。 */
    private void setupFab() {
        final int slop = dp(6);
        fab.setOnTouchListener(new View.OnTouchListener() {
            float downRawX, downRawY;
            int startLeft, startTop;
            boolean moved;

            @Override
            public boolean onTouch(View v, android.view.MotionEvent e) {
                FrameLayout.LayoutParams lp = (FrameLayout.LayoutParams) v.getLayoutParams();
                switch (e.getActionMasked()) {
                    case android.view.MotionEvent.ACTION_DOWN:
                        downRawX = e.getRawX();
                        downRawY = e.getRawY();
                        startLeft = lp.leftMargin;
                        startTop = lp.topMargin;
                        moved = false;
                        v.setAlpha(1f);
                        ui.removeCallbacks(dimFab);
                        return true;
                    case android.view.MotionEvent.ACTION_MOVE:
                        int dx = (int) (e.getRawX() - downRawX);
                        int dy = (int) (e.getRawY() - downRawY);
                        if (Math.abs(dx) > slop || Math.abs(dy) > slop) moved = true;
                        if (moved) {
                            View parent = (View) v.getParent();
                            int minL = insetsLeft, minT = insetsTop;
                            int maxL = Math.max(minL, parent.getWidth() - insetsRight - v.getWidth());
                            int maxT = Math.max(minT, parent.getHeight() - insetsBottom - v.getHeight());
                            lp.leftMargin = Math.max(minL, Math.min(maxL, startLeft + dx));
                            lp.topMargin = Math.max(minT, Math.min(maxT, startTop + dy));
                            v.setLayoutParams(lp);
                        }
                        return true;
                    case android.view.MotionEvent.ACTION_UP:
                        if (!moved) showMenu();
                        ui.postDelayed(dimFab, 4000);
                        return true;
                    case android.view.MotionEvent.ACTION_CANCEL:
                        ui.postDelayed(dimFab, 4000);
                        return true;
                }
                return false;
            }
        });
        ui.postDelayed(dimFab, 4000);
    }

    private void showMenu() {
        PopupMenu menu = new PopupMenu(this, fab);
        menu.getMenu().add(0, 1, 0, "刷新页面");
        menu.getMenu().add(0, 2, 1, "服务器地址");
        menu.getMenu().add(0, 3, 2, "清除网页缓存");
        menu.getMenu().add(0, 4, 3, "关于");
        menu.getMenu().add(0, 5, 4, (apiKey == null || apiKey.isEmpty()) ? "API Key（未绑定）" : "API Key（已绑定）");
        menu.setOnMenuItemClickListener(item -> {
            switch (item.getItemId()) {
                case 1:
                    reloadPage();
                    return true;
                case 2:
                    openSettings();
                    return true;
                case 3:
                    clearWebCache();
                    return true;
                case 4:
                    showAbout();
                    return true;
                case 5:
                    showKeyStatus();
                    return true;
            }
            return false;
        });
        menu.show();
    }

    /** 悬浮球 → 「API Key」：告诉用户当前是哪种认证，以及会话是怎么自愈的。 */
    private void showKeyStatus() {
        String state;
        if (apiKey == null || apiKey.isEmpty()) {
            state = "未绑定。App 走普通登录页：外网访问要输账号密码 + 短信验证码。\n\n"
                    + "想让 App 免短信，就在服务端后台「系统 → 移动端」为本账号生成一枚 Key，"
                    + "粘到「服务器地址 → API Key」里。";
        } else {
            state = "已绑定：" + Prefs.maskKey(apiKey) + "\n\n"
                    + "· 每次启动 App 会自动用它换登录态，全程不需要短信验证码；\n"
                    + "· 会话（Cookie）过期或被踢下线时，App 也会自动重换，用户无感；\n"
                    + "· 这枚 Key 只代表「这台设备的访问权」，权限仍按服务端账号的实时权限走。\n\n"
                    + "Key 泄露或换手机：让管理员在后台吊销，再生成一枚新的。";
        }
        new AlertDialog.Builder(this)
                .setTitle("API Key")
                .setMessage(state)
                .setPositiveButton("去设置", (d, w) -> openSettings())
                .setNegativeButton("知道了", null)
                .show();
    }

    // ---------------------------------------------------------------- WebView 配置

    private void configureWeb() {
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setUseWideViewPort(true);
        s.setLoadWithOverviewMode(true);
        s.setSupportZoom(false);
        s.setBuiltInZoomControls(false);
        s.setDisplayZoomControls(false);
        s.setJavaScriptCanOpenWindowsAutomatically(true);
        s.setSupportMultipleWindows(false); // target=_blank 就地打开，别弹新窗口
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setCacheMode(WebSettings.LOAD_DEFAULT);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE);
        if (Build.VERSION.SDK_INT >= 26) {
            s.setSafeBrowsingEnabled(true);
        }

        CookieManager cm = CookieManager.getInstance();
        cm.setAcceptCookie(true);
        cm.setAcceptThirdPartyCookies(web, true);

        WebView.setWebContentsDebuggingEnabled(true); // 测试版保留远程调试（chrome://inspect）

        // UA 尾部打上 App 标记：服务端日志/审计里能一眼分清「App 来的」和「浏览器来的」
        // （不用于放行任何东西，认证仍只看 Cookie / API Key）
        s.setUserAgentString(s.getUserAgentString() + " HVAccRM-App/" + appVersion());

        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                return handleUrl(request.getUrl());
            }

            @Override
            public void onPageStarted(WebView view, String url, Bitmap favicon) {
                // 只对远程页面显示：welcome/offline 是本地瞬时页面，闪一层加载层反而更糟
                if (url != null && url.startsWith("http")) {
                    loadPhase = PHASE_PAGE;
                    showLoading();
                }
                // 会话过期/被改密踢下线时，服务端会 303 到 /login?next=…
                // 绑了 API Key 的 App 不该看到登录页：这里就地重换 Cookie 再跳回原页面。
                maybeRelogin(url);
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                bar.setVisibility(View.GONE);
                hideLoading();
                // 真正进到业务页了 → 自动重登的账清零（下次会话过期重新计数）
                if (url != null && url.indexOf("/login") < 0) reloginTries = 0;
                // WebView 没拿到焦点时，第一次点击只会用来"取焦"，页面根本收不到 ——
                // 现场表现就是「点了拍照没反应，要点两下」。这里每次加载完成都主动取焦。
                view.setFocusable(true);
                view.setFocusableInTouchMode(true);
                view.requestFocus();
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request != null && request.isForMainFrame()) {
                    showOffline(error != null ? String.valueOf(error.getDescription()) : "网络不可用");
                }
            }

            @Override
            public void onReceivedHttpError(WebView view, WebResourceRequest request, WebResourceResponse errorResponse) {
                // 服务端开了安全入口时，没过门牌的一切页面都是 404（刻意的伪装）。
                // 首次配置的人看到「404 页面不存在」只会以为地址写错了，这里主动点破。
                if (request == null || !request.isForMainFrame() || errorResponse == null) return;
                if (errorResponse.getStatusCode() != 404) return;
                String u = request.getUrl() != null ? request.getUrl().toString() : "";
                if (!u.endsWith("/") && u.indexOf("/s/") < 0) return;
                if (Prefs.isPrivateHost(serverUrl)) return;
                if (System.currentTimeMillis() - gateHintAt < 60000) return;
                gateHintAt = System.currentTimeMillis();
                new AlertDialog.Builder(MainActivity.this)
                        .setTitle("打不开这个页面（404）")
                        .setMessage("服务端开了「安全入口」：外网访问必须先过门牌，否则一律返回 404"
                                + "（伪装成「页面不存在」，就是为了不告诉扫描器这里藏着系统）。\n\n"
                                + "当前入口：" + (gateEntry == null || gateEntry.isEmpty() ? "（未配置）" : gateEntry)
                                + "\n\n去「服务器地址」把入口串填上即可。")
                        .setPositiveButton("去设置", (d, w) -> openSettings())
                        .setNegativeButton("知道了", null)
                        .show();
            }
        });

        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onProgressChanged(WebView view, int p) {
                if (p >= 100) {
                    bar.setVisibility(View.GONE);
                } else {
                    bar.setVisibility(View.VISIBLE);
                    bar.setProgress(p);
                }
                // 加载层里那条细进度条跟着走：有百分比比纯转圈更能安抚人
                if (loadBarFill != null && loading != null
                        && loading.getVisibility() == View.VISIBLE) {
                    loadBarFill.setScaleX(Math.max(p, 1) / 100f);
                }
            }

            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> cb,
                                             FileChooserParams params) {
                if (filePathCallback != null) {
                    filePathCallback.onReceiveValue(null);
                }
                filePathCallback = cb;
                return pickFile(params);
            }
        });

        web.setDownloadListener((url, userAgent, contentDisposition, mimeType, contentLength) -> {
            // 用系统 DownloadManager，并把 WebView 的登录 Cookie 一起带上，否则会被踢回登录页
            try {
                String name = URLUtil.guessFileName(url, contentDisposition, mimeType);
                DownloadManager.Request req = new DownloadManager.Request(Uri.parse(url));
                String cookie = CookieManager.getInstance().getCookie(url);
                if (cookie != null && !cookie.isEmpty()) {
                    req.addRequestHeader("Cookie", cookie);
                }
                if (userAgent != null) {
                    req.addRequestHeader("User-Agent", userAgent);
                }
                req.setMimeType(mimeType);
                req.setTitle(name);
                req.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                try {
                    req.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name);
                } catch (Exception e) {
                    req.setDestinationInExternalFilesDir(MainActivity.this, null, name);
                }
                DownloadManager dm = (DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
                if (dm != null) {
                    dm.enqueue(req);
                    toast("已开始下载：" + name);
                }
            } catch (Exception e) {
                // 兜底：交给系统浏览器处理
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
                } catch (Exception ignore) {
                    toast("下载失败，请重试");
                }
            }
        });
    }

    // ---------------------------------------------------------------- 导航

    /** 统一处理 URL：自定义 scheme、站内放行、站外/电话/邮件交给外部。 */
    private boolean handleUrl(Uri u) {
        if (u == null) return false;
        String scheme = u.getScheme() == null ? "" : u.getScheme().toLowerCase();

        if ("crmapp".equals(scheme)) {
            String host = u.getHost() == null ? "" : u.getHost();
            if ("reload".equals(host)) reloadPage();
            else if ("settings".equals(host)) openSettings();
            else if ("about".equals(host)) showAbout();
            return true;
        }
        if ("tel".equals(scheme) || "sms".equals(scheme) || "mailto".equals(scheme)
                || "weixin".equals(scheme) || "alipays".equals(scheme) || "geo".equals(scheme)) {
            try {
                startActivity(new Intent(Intent.ACTION_VIEW, u));
            } catch (Exception ignore) {
            }
            return true;
        }
        if ("http".equals(scheme) || "https".equals(scheme)) {
            if (isSameSite(u)) return false;        // 站内：交给 WebView
            try {                                    // 站外：系统浏览器
                startActivity(new Intent(Intent.ACTION_VIEW, u));
            } catch (Exception ignore) {
            }
            return true;
        }
        return true; // file:// 等其它 scheme 一并拦下
    }

    private boolean isSameSite(Uri u) {
        try {
            Uri base = Uri.parse(serverUrl);
            String h1 = u.getHost();
            String h2 = base.getHost();
            if (h1 == null || h2 == null) return false;
            if (!h1.equalsIgnoreCase(h2)) return false;
            return effPort(u) == effPort(base);
        } catch (Exception e) {
            return false;
        }
    }

    private int effPort(Uri u) {
        if (u.getPort() > 0) return u.getPort();
        return "https".equalsIgnoreCase(u.getScheme()) ? 443 : 80;
    }

    private void loadHome() {
        if (!networkUp()) {
            showOffline("当前无网络连接");
            return;
        }
        web.loadUrl(entryUrl());
    }

    /**
     * 该打开的起始地址。
     *
     * 服务端开了「安全入口」时，外网访问 `/` 一律 404（这是刻意做成和「路由不存在」一样的
     * 伪装），必须先 GET `/s/<入口>`，服务端 303 回首页并下发一枚 30 天的签名 Cookie。
     * App 每次都从入口进：代价只是一个 303，换来 Cookie 永远不会在某个早上突然过期。
     *
     * 内网地址不用走（服务端按 IP 免检），所以只在公网 + 配了入口时才拼。
     */
    private String entryUrl() {
        if (gateEntry == null || gateEntry.isEmpty() || Prefs.isPrivateHost(serverUrl)) {
            return serverUrl + "/";
        }
        return serverUrl + "/s/" + Uri.encode(gateEntry) + "?next=/";
    }

    // ---------------------------------------------------------- API Key → 会话 Cookie

    /**
     * 启动 / 换服务器之后：绑了 API Key 就先换一枚会话 Cookie 再进首页。
     *
     * 为什么不是「每次请求都带 X-API-Key」：App 是 WebView 壳，页面全是服务端渲染，
     * WebView 没法给所有子资源统一加 header（只能全量代理，重且脆）。所以把 Key 用在
     * 唯一一个入口上，换回一枚普通会话 Cookie，之后一切照旧 —— 服务端业务代码零改动。
     */
    private void startWithSession() {
        if (apiKey == null || apiKey.isEmpty()) {
            loadHome();
            return;
        }
        if (!networkUp()) {
            showOffline("当前无网络连接");
            return;
        }
        loadPhase = PHASE_CONNECT;
        showLoading();
        new Thread(() -> {
            final String err = reloginBlocking();
            ui.post(() -> {
                hideLoading();
                if (err != null) {
                    toast("API Key 换登录态失败，已退回普通登录页");
                }
                loadHome();
            });
        }).start();
    }

    /**
     * 用 API Key 换一枚会话 Cookie 并写进 WebView 的 Cookie 存储。
     * 返回 null = 成功；否则返回一句能直接给人看的错误。
     *
     * 门牌（安全入口）要单独再过一次：App 的 HttpURLConnection 和 WebView 不共享
     * Cookie，服务端开了门牌时这个 API 请求也得带着 `crm_gate` 才不被回成 404。
     * 不把 `/api/mobile` 加进门牌白名单，是为了保住「公网看不到这套系统」的性质。
     */
    private String reloginBlocking() {
        HttpURLConnection conn = null;
        try {
            String gateCookie = fetchGateCookieValue();
            conn = (HttpURLConnection) new URL(serverUrl + "/api/mobile/session").openConnection();
            conn.setConnectTimeout(8000);
            conn.setReadTimeout(10000);
            conn.setRequestMethod("POST");
            conn.setDoOutput(true);
            conn.setInstanceFollowRedirects(false);
            conn.setRequestProperty("Content-Type", "application/json; charset=utf-8");
            conn.setRequestProperty("X-API-Key", apiKey);
            conn.setRequestProperty("User-Agent", appUa());
            if (gateCookie != null) conn.setRequestProperty("Cookie", gateCookie);
            byte[] body = "{}".getBytes("UTF-8");
            conn.setFixedLengthStreamingMode(body.length);
            OutputStream os = conn.getOutputStream();
            os.write(body);
            os.close();

            int code = conn.getResponseCode();
            if (code == 200) {
                String cookie = extractCookie(conn.getHeaderField("Set-Cookie"), "crm_session=");
                if (cookie == null) return "服务端没下发会话 Cookie（服务端版本可能太旧）";
                CookieManager cm = CookieManager.getInstance();
                cm.setAcceptCookie(true);
                cm.setCookie(serverUrl, cookie);
                if (gateCookie != null) cm.setCookie(serverUrl, gateCookie);
                cm.flush();
                return null;
            }
            if (code == 404) {
                return "服务端回 404：可能是「安全入口」没配对，或这台服务器不支持 API Key 登录。";
            }
            String text = snippet(conn.getErrorStream());
            return "服务端拒绝（HTTP " + code + "）" + (text.isEmpty() ? "" : "\n" + text);
        } catch (Exception e) {
            return "连不上服务端：" + e.getClass().getSimpleName();
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    /** 服务端开了安全入口时，先 GET /s/<入口> 换一枚 crm_gate Cookie；不需要则返回 null。 */
    private String fetchGateCookieValue() {
        if (gateEntry == null || gateEntry.isEmpty() || Prefs.isPrivateHost(serverUrl)) return null;
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(serverUrl + "/s/" + Uri.encode(gateEntry)).openConnection();
            c.setConnectTimeout(8000);
            c.setReadTimeout(8000);
            c.setInstanceFollowRedirects(false);
            c.setRequestProperty("User-Agent", appUa());
            if (c.getResponseCode() == 404) return null;
            return extractCookie(c.getHeaderField("Set-Cookie"), "crm_gate=");
        } catch (Exception e) {
            return null;
        } finally {
            if (c != null) c.disconnect();
        }
    }

    /** 从 Set-Cookie 头里截出 `name=value; Path=…` 这一段（属性交给 CookieManager 解析）。 */
    private String extractCookie(String header, String name) {
        if (header == null) return null;
        int i = header.indexOf(name);
        if (i < 0) return null;
        return header.substring(i).trim();
    }

    private String appUa() {
        return "HVAccRM-App/" + appVersion();
    }

    private String snippet(InputStream in) {
        if (in == null) return "";
        try {
            StringBuilder sb = new StringBuilder();
            byte[] buf = new byte[256];
            int n;
            while ((n = in.read(buf)) > 0 && sb.length() < 300) {
                sb.append(new String(buf, 0, n, "UTF-8"));
            }
            in.close();
            String s = sb.toString().trim();
            return s.length() > 300 ? s.substring(0, 300) + "…" : s;
        } catch (Exception e) {
            return "";
        }
    }

    /**
     * 页面落到 `/login` 时自动补救：有 Key 就重换 Cookie 再跳回 `next`。
     * 节流 5 秒，避免服务端持续 401 时连环重试；失败只弹一次对话框。
     */
    private void maybeRelogin(String url) {
        if (url == null || apiKey == null || apiKey.isEmpty()) return;
        final String next = nextFromLoginUrl(url);
        if (next == null) return;
        if (reloginTries >= 3) {          // 换到了 Cookie 却还是被踢回登录页 → 别再打转
            if (!keyWarned) {
                keyWarned = true;
                new AlertDialog.Builder(MainActivity.this)
                        .setTitle("自动登录不成功")
                        .setMessage("API Key 换到了登录态，但服务端仍然把页面导回登录页。\n\n"
                                + "常见原因：Key 属于另一个账号、账号被禁用，或服务端刚改过会话密钥。\n"
                                + "请到「服务器地址」重新填一枚 Key，或直接用密码登录。")
                        .setPositiveButton("去设置", (d, w) -> openSettings())
                        .setNegativeButton("知道了", null)
                        .show();
            }
            return;
        }
        long now = System.currentTimeMillis();
        if (now - lastReloginAt < 5000) return;
        lastReloginAt = now;
        new Thread(() -> {
            final String err = reloginBlocking();
            ui.post(() -> {
                if (err == null) {
                    reloginTries++;
                    if (web != null) web.loadUrl(serverUrl + next);
                    return;
                }
                if (keyWarned) return;
                keyWarned = true;
                new AlertDialog.Builder(MainActivity.this)
                        .setTitle("API Key 失效")
                        .setMessage(err + "\n\n到「服务器地址」里重新填一枚 Key，"
                                + "或让管理员在后台「系统 → 移动端」重新生成。")
                        .setPositiveButton("去设置", (d, w) -> openSettings())
                        .setNegativeButton("用密码登录", null)
                        .show();
            });
        }).start();
    }

    /** 从 `/login?next=%2Fcustomers` 里取出安全的站内落点；不是登录页返回 null。 */
    private String nextFromLoginUrl(String url) {
        try {
            Uri u = Uri.parse(url);
            String path = u.getPath() == null ? "" : u.getPath();
            if (!"/login".equals(path) && !path.startsWith("/login/")) return null;
            String n = u.getQueryParameter("next");
            if (TextUtils.isEmpty(n)) return "/";
            // 与服端 safe_next 同口径：只接受站内绝对路径，挡掉 //evil.com
            return (n.startsWith("/") && !n.startsWith("//")) ? n : "/";
        } catch (Exception e) {
            return "/";
        }
    }

    private void reloadPage() {
        if (web == null) return;   // 加载层还盖着、WebView 没建好时点了刷新
        String cur = web.getUrl();
        if (cur == null || cur.startsWith("file://")) loadHome();
        else {
            if (!networkUp()) { showOffline("当前无网络连接"); return; }
            web.reload();
        }
    }

    private boolean networkUp() {
        try {
            ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            if (cm == null) return true;
            NetworkInfo ni = cm.getActiveNetworkInfo();
            return ni != null && ni.isConnected();
        } catch (Exception e) {
            return true;
        }
    }

    private void showOffline(String reason) {
        if (bar != null) bar.setVisibility(View.GONE);
        hideLoading();
        if (web == null) return;
        String page = "file:///android_asset/offline.html?reason="
                + Uri.encode(reason == null ? "" : reason)
                + "&server=" + Uri.encode(serverUrl);
        web.loadUrl(page);
    }

    private void clearWebCache() {
        if (web == null) return;
        web.clearCache(true);
        web.clearFormData();
        web.clearHistory();
        toast("网页缓存已清除（登录状态保留）");
    }

    private void openSettings() {
        Intent i = new Intent(this, SettingsActivity.class);
        i.putExtra(SettingsActivity.EXTRA_CURRENT, serverUrl);
        startActivityForResult(i, REQ_SETTINGS);
    }

    /** 从 APK 元数据读版本号，免得每次发版还在代码里改一遍。 */
    private String appVersion() {
        try {
            return getPackageManager().getPackageInfo(getPackageName(), 0).versionName;
        } catch (Exception e) {
            return "?";
        }
    }

    private void showAbout() {
        String ua = web.getSettings().getUserAgentString();
        String auth = (apiKey == null || apiKey.isEmpty())
                ? "账号密码（外网访问需短信验证码）"
                : "API Key " + Prefs.maskKey(apiKey) + "（不需要短信验证码）";
        new AlertDialog.Builder(this)
                .setTitle("暖通CRM 移动端")
                .setMessage("版本：" + appVersion() + "（测试版）\n"
                        + "当前服务器：" + serverUrl + "\n"
                        + "认证方式：" + auth + "\n\n"
                        + "承载内核：" + System.getProperty("http.agent") + "\n\n"
                        + "提示：长按/轻点左侧悬浮球可刷新页面或切换服务器。")
                .setPositiveButton("知道了", null)
                .setNeutralButton("改服务器", (d, w) -> openSettings())
                .show();
    }

    private void toast(String msg) {
        Toast.makeText(this, msg, Toast.LENGTH_SHORT).show();
    }

    // ---------------------------------------------------------------- 返回键

    @Override
    public void onBackPressed() {
        if (web == null) {   // 还没建 WebView，直接走默认退出逻辑
            super.onBackPressed();
            return;
        }
        if (web.canGoBack()) {
            web.goBack();
            return;
        }
        long now = System.currentTimeMillis();
        if (now - lastBackPressedAt < 2000) {
            super.onBackPressed();
        } else {
            lastBackPressedAt = now;
            toast("再按一次退出");
        }
    }

    // ---------------------------------------------------------------- 文件选择 / 拍照

    /** 判断这次 <input type=file> 想要什么，据此决定给「拍照 + 图库」还是「文件管理器」。 */
    private boolean pickFile(WebChromeClient.FileChooserParams params) {
        boolean wantsImage = false;
        boolean allowMultiple = false;
        if (params != null) {
            try {
                allowMultiple = params.getMode() == WebChromeClient.FileChooserParams.MODE_OPEN_MULTIPLE;
                String[] accepts = params.getAcceptTypes();
                if (accepts != null) {
                    for (String a : accepts) {
                        if (a == null) continue;
                        String low = a.toLowerCase();
                        if (low.contains("image") || low.contains(".jpg") || low.contains(".png")
                                || low.contains(".jpeg") || low.contains(".webp") || low.contains(".heic")) {
                            wantsImage = true;
                        }
                    }
                }
            } catch (Exception ignore) {
            }
        }
        if (params == null) wantsImage = true;

        Intent content = new Intent(Intent.ACTION_GET_CONTENT);
        content.addCategory(Intent.CATEGORY_OPENABLE);
        content.setType(wantsImage ? "image/*" : "*/*");
        if (wantsImage) content.putExtra("android.content.extra.SHOW_ADVANCED", true);
        if (allowMultiple) content.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);

        Intent chooser = Intent.createChooser(content, wantsImage ? "选择照片来源" : "选择文件");

        Intent capture = null;
        if (wantsImage) {
            capture = buildCaptureIntent();
            if (capture != null) {
                chooser.putExtra(Intent.EXTRA_INITIAL_INTENTS, new Intent[]{capture});
            }
        }

        try {
            startActivityForResult(chooser, REQ_FILE);
            return true;
        } catch (Exception e) {
            filePathCallback = null;
            cameraOutUri = null;
            toast("无法打开文件选择器");
            return false;
        }
    }

    /** 构造拍照 intent；输出走自家的 content:// provider（file:// 在 Android 7+ 会被系统拒绝）。 */
    private Intent buildCaptureIntent() {
        try {
            if (!getPackageManager().hasSystemFeature(PackageManager.FEATURE_CAMERA_ANY)) {
                return null;
            }
            File dir = SimpleFileProvider.cameraDir(this);
            File out = new File(dir, "crm_" + System.currentTimeMillis() + ".jpg");
            cameraOutUri = SimpleFileProvider.newCameraUri(this, out);
            Intent i = new Intent(MediaStore.ACTION_IMAGE_CAPTURE);
            i.putExtra(MediaStore.EXTRA_OUTPUT, cameraOutUri);
            i.addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION | Intent.FLAG_GRANT_READ_URI_PERMISSION);
            if (i.resolveActivity(getPackageManager()) == null) {
                cameraOutUri = null;
                return null;
            }
            return i;
        } catch (Exception e) {
            cameraOutUri = null;
            return null;
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);

        if (requestCode == REQ_SETTINGS) {
            String saved = Prefs.getServerOrNull(this);
            if (saved != null) {
                serverUrl = saved;
                gateEntry = Prefs.getGateOrNull(this);
                apiKey = Prefs.getApiKeyOrNull(this);
                keyWarned = false;      // 重新填过 Key，之前的失效提示作废
                startWithSession();
            }
            return;
        }

        if (requestCode == REQ_FILE) {
            Uri[] results = null;
            if (resultCode == RESULT_OK) {
                if (data != null && data.getData() != null) {
                    // 来自图库/文件管理器
                    ClipData clip = data.getClipData();
                    if (clip != null && clip.getItemCount() > 0) {
                        results = new Uri[clip.getItemCount()];
                        for (int i = 0; i < clip.getItemCount(); i++) {
                            results[i] = clip.getItemAt(i).getUri();
                        }
                    } else {
                        results = new Uri[]{data.getData()};
                    }
                } else if (cameraOutUri != null) {
                    // 来自相机：文件已由相机写入 cameraOutUri 指向的位置
                    results = new Uri[]{cameraOutUri};
                }
            }
            if (filePathCallback != null) {
                filePathCallback.onReceiveValue(results);
                filePathCallback = null;
            }
            cameraOutUri = null;
        }
    }

    /** 相机照片留在 cache，清掉三天前的，别让缓存无限长。 */
    private void cleanOldCameraFiles() {
        new Thread(() -> {
            try {
                File dir = SimpleFileProvider.cameraDir(this);
                File[] files = dir.listFiles();
                if (files == null) return;
                long cut = System.currentTimeMillis() - 3L * 24 * 3600 * 1000;
                for (File f : files) {
                    if (f.isFile() && f.lastModified() < cut) {
                        //noinspection ResultOfMethodCallIgnored
                        f.delete();
                    }
                }
            } catch (Exception ignore) {
            }
        }).start();
    }
}
