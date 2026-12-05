package cn.ii2.hvaccrm;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.graphics.Color;
import android.os.Bundle;
import android.text.InputType;
import android.text.TextUtils;
import android.text.method.HideReturnsTransformationMethod;
import android.text.method.PasswordTransformationMethod;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.inputmethod.EditorInfo;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;

/**
 * 服务器地址设置页。
 * 测试版刻意保留「手工填地址 + 现场测试连接」——真机联调时最常见的问题就是地址写错、
 * 内网 IP 写了外网域名、HTTP/HTTPS 混了，这里当场就能看出来。
 */
public class SettingsActivity extends Activity {

    static final String EXTRA_CURRENT = "current";

    private static final int FG = 0xFF353A41;
    private static final int MUTED = 0xFF6B7280;

    private EditText input;
    private EditText gateInput;
    private EditText keyInput;
    private TextView keyToggle;
    private TextView hint;
    private Button testBtn;
    private Button keyBtn;
    private Button saveBtn;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setTitle("服务器地址");

        String current = getIntent().getStringExtra(EXTRA_CURRENT);
        if (TextUtils.isEmpty(current)) current = Prefs.getServerOrNull(this);
        if (TextUtils.isEmpty(current)) current = Prefs.DEFAULT_SERVER;

        final View content = buildView(current);
        setContentView(content);
        // Android 15 强制 edge-to-edge：不自己让位，顶部标题会被信号栏压住
        EdgeToEdge.apply(content, new EdgeToEdge.OnInsets() {
            @Override public void onInsets(int l, int t, int r, int b) {
                content.setPadding(l, t, r, b);
                if (content instanceof ViewGroup) {
                    // 滚动时内容可以滑到状态栏底下，视觉更连贯
                    ((ViewGroup) content).setClipToPadding(false);
                }
            }
        });
    }

    private int dp(float v) {
        return (int) (v * getResources().getDisplayMetrics().density + 0.5f);
    }

    private View buildView(String current) {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setBackgroundColor(0xFFEFEBE3);
        box.setPadding(dp(18), dp(18), dp(18), dp(18));

        TextView title = new TextView(this);
        title.setText("连接哪台服务器");
        title.setTextSize(20);
        title.setTextColor(FG);
        title.setGravity(Gravity.START);
        box.addView(title, lp(-1, -2, 0, 0, 0, dp(6)));

        TextView desc = new TextView(this);
        desc.setText("填 CRM 的访问地址即可，http:// 或 https:// 都能用。\n"
                + "· 局域网：http://192.168.1.100:8090\n"
                + "· 外网：https://crm.example.com（端口按你的部署来，如 :8443）\n"
                + "（以上只是格式示例，请换成你自己的地址）");
        desc.setTextSize(13);
        desc.setTextColor(MUTED);
        desc.setLineSpacing(dp(3), 1f);
        box.addView(desc, lp(-1, -2, 0, 0, 0, dp(14)));

        input = new EditText(this);
        input.setText(current);
        input.setTextSize(16);
        input.setTextColor(FG);
        input.setSingleLine(true);
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        input.setImeOptions(EditorInfo.IME_ACTION_DONE);
        input.setHint("https://crm.example.com");
        box.addView(input, lp(-1, -2, 0, 0, 0, dp(10)));

        LinearLayout quick = new LinearLayout(this);
        quick.setOrientation(LinearLayout.HORIZONTAL);
        Button lan = smallButton("用内网地址");
        lan.setOnClickListener(v -> input.setText("http://192.168.1.100:8090"));
        Button wan = smallButton("用外网域名");
        wan.setOnClickListener(v -> input.setText("https://crm.example.com"));
        quick.addView(lan, new LinearLayout.LayoutParams(0, dp(40), 1f));
        quick.addView(wan, lp(0, dp(40), 1f, dp(8), 0, 0, 0));
        box.addView(quick, lp(-1, -2, 0, 0, 0, dp(12)));

        TextView gateLabel = new TextView(this);
        gateLabel.setText("安全入口（可选）");
        gateLabel.setTextSize(14);
        gateLabel.setTextColor(FG);
        box.addView(gateLabel, lp(-1, -2, 0, 0, 0, dp(4)));

        gateInput = new EditText(this);
        String g0 = Prefs.getGateOrNull(this);
        gateInput.setText(g0 == null ? "" : g0);
        gateInput.setTextSize(16);
        gateInput.setTextColor(FG);
        gateInput.setSingleLine(true);
        gateInput.setInputType(InputType.TYPE_CLASS_TEXT);
        gateInput.setImeOptions(EditorInfo.IME_ACTION_DONE);
        gateInput.setHint("没开门牌就留空，例如 your-gate");
        box.addView(gateInput, lp(-1, -2, 0, 0, 0, dp(4)));

        TextView gateTip = new TextView(this);
        gateTip.setText("服务端在「系统 → 安全入口」里设过入口串就填这里。"
                + "App 启动时自动过门牌、记住 30 天，不用每次手输；内网地址不用填。\n"
                + "也可以直接把 …/s/your-gate 粘进地址栏，会自动拆开。");
        gateTip.setTextSize(12);
        gateTip.setTextColor(MUTED);
        gateTip.setLineSpacing(dp(2), 1f);
        box.addView(gateTip, lp(-1, -2, 0, 0, 0, dp(14)));

        // ---- API Key：把本机登记为可信设备（免短信，但不免账号密码）----
        // 标题行右侧挂一个「显示/隐藏」开关：默认打码，防止截图/旁人扫一眼就把 Key 抄走
        LinearLayout keyLabelRow = new LinearLayout(this);
        keyLabelRow.setOrientation(LinearLayout.HORIZONTAL);
        keyLabelRow.setGravity(Gravity.CENTER_VERTICAL);

        TextView keyLabel = new TextView(this);
        keyLabel.setText("API Key（手机端专用）");
        keyLabel.setTextSize(14);
        keyLabel.setTextColor(FG);
        keyLabelRow.addView(keyLabel, new LinearLayout.LayoutParams(0, -2, 1f));

        keyToggle = new TextView(this);
        keyToggle.setText("显示");
        keyToggle.setTextSize(13);
        keyToggle.setTextColor(0xFF8C7A66);
        keyToggle.setGravity(Gravity.CENTER_VERTICAL | Gravity.END);
        keyToggle.setPadding(dp(10), dp(6), 0, dp(6));
        keyLabelRow.addView(keyToggle, new LinearLayout.LayoutParams(-2, -2));
        box.addView(keyLabelRow, lp(-1, -2, 0, 0, 0, dp(4)));

        keyInput = new EditText(this);
        String k0 = Prefs.getApiKeyOrNull(this);
        keyInput.setText(k0 == null ? "" : k0);
        keyInput.setTextSize(15);
        keyInput.setTextColor(FG);
        keyInput.setSingleLine(true);
        // 默认按密码显示（·······）：getTransformationMethod 才是真正决定「看起来是不是明文」的那一层，
        // setInputType 只影响键盘布局与输入法联想，两者要一起设。
        keyInput.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        keyInput.setTransformationMethod(PasswordTransformationMethod.getInstance());
        keyInput.setImeOptions(EditorInfo.IME_ACTION_DONE);
        keyInput.setHint("hvcrm_xxxxxxxxxxxx_……（可留空）");
        box.addView(keyInput, lp(-1, -2, 0, 0, 0, dp(4)));

        keyToggle.setOnClickListener(v -> {
            boolean masked = keyInput.getTransformationMethod() instanceof PasswordTransformationMethod;
            if (masked) {
                keyInput.setTransformationMethod(HideReturnsTransformationMethod.getInstance());
                keyToggle.setText("隐藏");
            } else {
                keyInput.setTransformationMethod(PasswordTransformationMethod.getInstance());
                keyToggle.setText("显示");
            }
            // 切换 transformationMethod 会重排文字，光标要手动挪回末尾，否则会跳到开头
            keyInput.setSelection(keyInput.length());
        });

        TextView keyTip = new TextView(this);
        keyTip.setText("在服务端后台「系统 → 移动端」为你的账号生成一枚 Key，粘到这里。\n"
                + "· 填了 Key：这台手机被登记为可信设备，登录时**不再需要短信验证码**；\n"
                + "· 但账号密码仍然要输 —— Key 只替你省一条短信，不替你登录；\n"
                + "· 留空：走普通登录页（外网访问需密码 + 短信验证码）；\n"
                + "· 输入框默认打码，点右上「显示」才看得到原文（防止截图/旁人扫一眼抄走）；\n"
                + "· Key 丢了或泄露：让管理员在后台吊销，重新生成一枚即可。");
        keyTip.setTextSize(12);
        keyTip.setTextColor(MUTED);
        keyTip.setLineSpacing(dp(2), 1f);
        box.addView(keyTip, lp(-1, -2, 0, 0, 0, dp(10)));

        keyBtn = new Button(this);
        keyBtn.setText("验证 Key");
        keyBtn.setOnClickListener(v -> testApiKey());
        box.addView(keyBtn, lp(-1, dp(44), 0, 0, 0, dp(8)));

        hint = new TextView(this);
        hint.setTextSize(13);
        hint.setTextColor(MUTED);
        hint.setText("");
        hint.setMinimumHeight(dp(20));
        hint.setLineSpacing(dp(2), 1f);
        box.addView(hint, lp(-1, -2, 0, 0, 0, dp(10)));

        testBtn = new Button(this);
        testBtn.setText("测试连接");
        testBtn.setOnClickListener(v -> testConnection());
        box.addView(testBtn, lp(-1, dp(46), 0, 0, 0, dp(8)));

        saveBtn = new Button(this);
        saveBtn.setText("保存并进入");
        saveBtn.setOnClickListener(v -> save());
        box.addView(saveBtn, lp(-1, dp(48), 0, 0, 0, 0));

        TextView tip = new TextView(this);
        tip.setText("\n提示：保存后可在 App 右下角悬浮球里随时改回来。");
        tip.setTextSize(12);
        tip.setTextColor(MUTED);
        box.addView(tip, lp(-1, -2, 0, 0, 0, 0));

        ScrollView sc = new ScrollView(this);
        sc.setBackgroundColor(0xFFEFEBE3);
        sc.addView(box, new ScrollView.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        return sc;
    }

    private Button smallButton(String text) {
        Button b = new Button(this);
        b.setText(text);
        b.setTextSize(13);
        b.setAllCaps(false);
        return b;
    }

    private LinearLayout.LayoutParams lp(int w, int h, int l, int t, int r, int b) {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(w, h);
        p.setMargins(l, t, r, b);
        return p;
    }

    private LinearLayout.LayoutParams lp(int w, int h, float weight, int l, int t, int r, int b) {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(w, h, weight);
        p.setMargins(l, t, r, b);
        return p;
    }

    // ---------------------------------------------------------------- 动作

    private void save() {
        // 地址里粘了 /s/xxx 的话，拆成「站点地址 + 入口串」，别把入口串留在 base 里
        String[] parts = Prefs.splitGate(input.getText().toString());
        String url = parts[0];
        String gate = parts[1] != null ? parts[1] : Prefs.cleanGate(gateInput.getText().toString());
        try {
            new URL(url);
        } catch (Exception e) {
            Toast.makeText(this, "地址格式不对，请检查", Toast.LENGTH_LONG).show();
            return;
        }
        Prefs.setServer(this, url);
        Prefs.setGate(this, gate);
        // 空 → 清除（回到普通登录页）；非空 → App 启动时用它把本机登记为可信设备
        Prefs.setApiKey(this, keyInput.getText().toString());
        String k = Prefs.getApiKeyOrNull(this);
        Toast.makeText(this, k == null ? "已保存（未绑定 API Key）" : "已保存，API Key " + Prefs.maskKey(k),
                Toast.LENGTH_SHORT).show();
        setResult(RESULT_OK, new Intent().putExtra(EXTRA_CURRENT, url));
        finish();
    }

    /**
     * 验证 API Key：直接打 `/api/mobile/session`，把服务端原话显示出来。
     *
     * 真机联调里「Key 填错了」和「门牌没过」在 App 上都表现为「进不去」，
     * 这个按钮把两者分开：404 = 门牌/路由问题，401 = Key 本身不对。
     */
    private void testApiKey() {
        final String[] parts = Prefs.splitGate(input.getText().toString());
        final String url = parts[0];
        final String gate = parts[1] != null ? parts[1] : Prefs.cleanGate(gateInput.getText().toString());
        final String key = Prefs.cleanKey(keyInput.getText().toString());
        if (key == null) {
            hint.setTextColor(0xFFC62828);
            hint.setText("这一格没填 Key。要走普通登录（外网需短信验证码）就把它留空直接保存。");
            return;
        }
        keyBtn.setEnabled(false);
        keyBtn.setText("验证中…");
        hint.setTextColor(MUTED);
        hint.setText("正在把这台手机登记为可信设备…");

        new Thread(() -> {
            final String[] msg = new String[2];
            HttpURLConnection conn = null;
            try {
                String gateCookie = fetchGateCookie(url, gate);
                conn = (HttpURLConnection) new URL(url + "/api/mobile/session").openConnection();
                conn.setConnectTimeout(8000);
                conn.setReadTimeout(10000);
                conn.setRequestMethod("POST");
                conn.setDoOutput(true);
                conn.setInstanceFollowRedirects(false);
                conn.setRequestProperty("Content-Type", "application/json; charset=utf-8");
                conn.setRequestProperty("X-API-Key", key);
                if (gateCookie != null) conn.setRequestProperty("Cookie", gateCookie);
                byte[] body = "{}".getBytes("UTF-8");
                conn.setFixedLengthStreamingMode(body.length);
                java.io.OutputStream os = conn.getOutputStream();
                os.write(body);
                os.close();

                int code = conn.getResponseCode();
                String text;
                try {
                    text = readSnippet(conn.getInputStream(), 400);
                } catch (Exception ex) {
                    text = readSnippet(conn.getErrorStream(), 400);
                }
                if (code == 200) {
                    msg[0] = "✓ Key 有效，这台手机已登记为可信设备\n"
                            + "以后登录只输账号密码，不再收短信验证码。\n\n服务端返回：" + text;
                    msg[1] = "ok";
                } else if (code == 404) {
                    msg[0] = "✗ 服务端回 404\n"
                            + "两种可能：① 开了安全入口但入口串没填/填错（先点「测试连接」过门牌）；"
                            + "② 服务端版本太旧，还没有 /api/mobile/session 这个接口。";
                    msg[1] = "fail";
                } else if (code == 401 || code == 403) {
                    msg[0] = "✗ Key 无效或已失效（HTTP " + code + "）\n" + text;
                    msg[1] = "fail";
                } else {
                    msg[0] = "✗ 服务端返回 HTTP " + code + "\n" + text;
                    msg[1] = "fail";
                }
            } catch (Exception e) {
                msg[0] = "✗ 连不上：" + e.getClass().getSimpleName()
                        + (e.getMessage() != null ? "\n" + e.getMessage() : "");
                msg[1] = "fail";
            } finally {
                if (conn != null) conn.disconnect();
            }
            runOnUiThread(() -> {
                keyBtn.setEnabled(true);
                keyBtn.setText("验证 Key");
                hint.setText(msg[0]);
                hint.setTextColor("ok".equals(msg[1]) ? 0xFF2E7D32 : 0xFFC62828);
            });
        }).start();
    }

    /** 服务端开了安全入口时，先 GET /s/&lt;入口&gt; 换一枚 crm_gate Cookie（内网不需要）。 */
    private String fetchGateCookie(String url, String gate) {
        if (gate == null || Prefs.isPrivateHost(url)) return null;
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(url + "/s/" + gate).openConnection();
            c.setConnectTimeout(8000);
            c.setReadTimeout(8000);
            c.setInstanceFollowRedirects(false);
            if (c.getResponseCode() == 404) return null;  // 入口串不对：让调用方自己解释 404
            String sc = c.getHeaderField("Set-Cookie");
            if (sc != null && sc.contains("crm_gate=")) return sc.split(";")[0].trim();
            return null;
        } catch (Exception e) {
            return null;
        } finally {
            if (c != null) c.disconnect();
        }
    }

    private void testConnection() {
        final String[] parts = Prefs.splitGate(input.getText().toString());
        final String url = parts[0];
        final String gate = parts[1] != null ? parts[1] : Prefs.cleanGate(gateInput.getText().toString());
        final boolean gated = gate != null && !Prefs.isPrivateHost(url);

        testBtn.setEnabled(false);
        testBtn.setText("测试中…");
        hint.setTextColor(MUTED);
        hint.setText(gated ? "正在过安全入口，再连接 " + url + " …" : "正在连接 " + url + " …");

        new Thread(() -> {
            final String[] msg = new String[2]; // [文本, "ok"/"fail"]
            final String[] cookie = new String[1];
            HttpURLConnection conn = null;
            try {
                // 第一跳：服务端开了安全入口时，必须先 GET /s/<入口> 换 Cookie。
                // 否则 /health 会和其它所有页面一样被回成 404 —— 门牌的伪装就是「当它不存在」。
                if (gated) {
                    conn = (HttpURLConnection) new URL(url + "/s/" + gate).openConnection();
                    conn.setConnectTimeout(8000);
                    conn.setReadTimeout(8000);
                    conn.setInstanceFollowRedirects(false);
                    int gc = conn.getResponseCode();
                    String sc = conn.getHeaderField("Set-Cookie");
                    conn.disconnect();
                    conn = null;
                    if (gc == 404) {
                        msg[0] = "✗ 安全入口不正确（HTTP 404）\n"
                                + "服务端把「过门牌」和「页面不存在」回成同一个 404，"
                                + "出现这个基本就是入口串对不上。\n"
                                + "把「系统 → 安全入口」里那条原样复制过来。";
                        msg[1] = "fail";
                    } else if (sc != null && sc.contains("crm_gate=")) {
                        cookie[0] = sc.split(";")[0].trim();
                    } else if (gc >= 500) {
                        msg[0] = "✗ 过安全入口失败（HTTP " + gc + "）";
                        msg[1] = "fail";
                    }
                }

                if (msg[1] == null) {
                    URL u = new URL(url + "/health");
                    conn = (HttpURLConnection) u.openConnection();
                    conn.setConnectTimeout(8000);
                    conn.setReadTimeout(8000);
                    conn.setRequestMethod("GET");
                    conn.setInstanceFollowRedirects(false);
                    if (cookie[0] != null) conn.setRequestProperty("Cookie", cookie[0]);
                    int code = conn.getResponseCode();
                    String body;
                    try {
                        body = readSnippet(conn.getInputStream(), 200);
                    } catch (Exception ex) {
                        body = readSnippet(conn.getErrorStream(), 200);
                    }
                    if (code >= 200 && code < 300) {
                        msg[0] = "✓ 连接成功（HTTP " + code + "）\n" + body
                                + (gated ? "\n安全入口：已通过" : "");
                        msg[1] = "ok";
                    } else if (code == 404 && gated) {
                        msg[0] = "△ 入口通了，但 /health 仍是 404\n"
                                + "入口串没问题，是服务端那边没有 /health 路由。";
                        msg[1] = "fail";
                    } else if (code >= 300 && code < 400) {
                        msg[0] = "△ 服务端返回跳转（HTTP " + code + "）\n地址可能少了 / 或证书/反代有问题。";
                        msg[1] = "fail";
                    } else {
                        msg[0] = "✗ 服务端返回 HTTP " + code + "\n" + body;
                        msg[1] = "fail";
                    }
                }
            } catch (Exception e) {
                msg[0] = "✗ 连不上：" + e.getClass().getSimpleName()
                        + (e.getMessage() != null ? "\n" + e.getMessage() : "")
                        + "\n请确认手机和服务器在同一网络，或域名/端口写对了。";
                msg[1] = "fail";
            } finally {
                if (conn != null) conn.disconnect();
            }
            runOnUiThread(() -> {
                testBtn.setEnabled(true);
                testBtn.setText("测试连接");
                hint.setText(msg[0]);
                hint.setTextColor("ok".equals(msg[1]) ? 0xFF2E7D32 : 0xFFC62828);
                if ("ok".equals(msg[1])) {
                    input.setText(Prefs.normalize(input.getText().toString()));
                }
            });
        }).start();
    }

    private String readSnippet(InputStream in, int max) {
        if (in == null) return "";
        try {
            StringBuilder sb = new StringBuilder();
            byte[] buf = new byte[512];
            int n;
            while ((n = in.read(buf)) > 0 && sb.length() < max) {
                sb.append(new String(buf, 0, n, "UTF-8"));
            }
            in.close();
            String s = sb.toString().trim();
            return s.length() > max ? s.substring(0, max) + "…" : s;
        } catch (Exception e) {
            return "";
        }
    }
}
