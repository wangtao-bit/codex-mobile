package local.codex.pocket;

import android.app.Activity;
import android.app.ProgressDialog;
import android.content.ClipData;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.view.*;
import android.widget.*;
import android.webkit.*;
import java.io.*;
import java.net.URL;
import javax.net.ssl.HttpsURLConnection;
import java.util.ArrayList;

public final class MainActivity extends Activity {
    private static final int INK=0xff142f2d, MUTE=0xff637574, GREEN=0xff13564c, PAPER=0xfffbfbf8;
    private FrameLayout root;
    private WebView view;
    private static final int PICK_ATTACHMENTS=33, SAVE_FILE=34;
    private String pendingFile;
    private ProgressDialog progress;
    private volatile boolean canceled;
    private ValueCallback<Uri[]> pendingAttachments;
    private static final String RELAY=ComputerBook.PRIMARY;
    private String endpoint,previous;
    private boolean failed, foreground;
    private int retryDelay=2000;
    private final Runnable retry = () -> { if (foreground && failed && view!=null) load(); };

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        book=new ComputerBook(getPreferences(MODE_PRIVATE).getAll());
        String saved=getPreferences(MODE_PRIVATE).getString("url", "");
        previous=getPreferences(MODE_PRIVATE).getString("previous", "");
        if(legacy(saved))previous=saved;
        if(!legacy(previous))previous="";
        endpoint=legacy(saved)?saved:book.last(saved);
        layout();
        connect();
    }
    // Only the previously paired origin may be reopened during the upgrade.
    private static boolean legacy(String url) {
        return url.matches("https://[a-z0-9-]+(?:\\.[a-z0-9-]+)+\\.ts\\.net:8743/");
    }
    private ComputerBook book;
    private TextView computer;
    private final java.util.Map<String, WebView> drafts = new java.util.HashMap<>();
    private boolean changing;
    private void layout() {
        LinearLayout shell = new LinearLayout(this);
        shell.setFitsSystemWindows(true);
        shell.setOrientation(LinearLayout.VERTICAL);
        shell.setBackgroundColor(PAPER);
        LinearLayout bar = new LinearLayout(this);
        bar.setGravity(Gravity.CENTER_VERTICAL);
        bar.setPadding(dp(16),0,dp(16),0);
        bar.setBackgroundColor(0xffeaf1ff);
        computer=label(bar,"",14,0xff162035,0);
        computer.setSingleLine(true);
        computer.setEllipsize(android.text.TextUtils.TruncateAt.END);
        computer.setTypeface(null,Typeface.BOLD);
        computer.setLayoutParams(new LinearLayout.LayoutParams(0,-2,1));
        label(bar,"切换电脑  ▾",14,0xff1958d3,0).setTypeface(null,Typeface.BOLD);
        bar.setOnClickListener(v -> computers());
        shell.addView(bar,new LinearLayout.LayoutParams(-1,dp(44)));
        root = new FrameLayout(this);
        shell.addView(root, new LinearLayout.LayoutParams(-1,0,1));
        setContentView(shell);
        title();
    }
    private void title() {
        String name=book.names.get(endpoint);
        String id=ComputerBook.number(endpoint);
        computer.setText((name==null?"旧入口":name)+(id.isEmpty()?"":"  ·  "+id.substring(8)));
    }
    // Only probe the public shell. No saved pairing code or conversation is needed.
    private static boolean reachable(String address) {
        HttpsURLConnection c=null;
        try {
            c=(HttpsURLConnection)new URL(address+"app.webmanifest").openConnection();
            c.setRequestMethod("HEAD");
            c.setInstanceFollowRedirects(false);
            c.setUseCaches(false);
            c.setConnectTimeout(4500);
            c.setReadTimeout(4500);
            return c.getResponseCode()==200 && c.getContentType()!=null &&
                "application/manifest+json".equalsIgnoreCase(c.getContentType().split(";",2)[0].trim());
        } catch (IOException | RuntimeException error) {
            return false;
        } finally {
            if(c!=null)c.disconnect();
        }
    }
    private void computers() {
        if(changing)return;
        ScrollView scroll=new ScrollView(this);
        LinearLayout body=new LinearLayout(this);
        body.setOrientation(LinearLayout.VERTICAL);
        body.setPadding(dp(12),dp(8),dp(12),dp(8));
        scroll.addView(body);
        android.app.AlertDialog box=new android.app.AlertDialog.Builder(this)
            .setTitle("切换电脑").setView(scroll)
            .setPositiveButton("＋ 添加电脑",(d,i)->edit(null))
            .setNegativeButton("关闭",null).create();
        java.util.concurrent.ExecutorService probes=java.util.concurrent.Executors.newFixedThreadPool(4);
        box.setOnDismissListener(d->probes.shutdownNow());
        for(String url:book.names.keySet()){
            boolean active=endpoint.equals(url);
            LinearLayout row=new LinearLayout(this);
            row.setGravity(Gravity.CENTER_VERTICAL);
            row.setPadding(dp(12),dp(10),0,dp(10));
            row.setBackground(surface(active?0xffeaf1ff:0xffffffff));
            LinearLayout detail=new LinearLayout(this);
            detail.setOrientation(LinearLayout.VERTICAL);
            TextView name=label(detail,book.names.get(url),16,INK,0);
            name.setTypeface(null,Typeface.BOLD);
            label(detail,(active?"当前 · ":"")+ComputerBook.shortLabel(url)
                +(drafts.containsKey(url)?" · 有草稿":""),12,active?0xff1958d3:MUTE,3);
            TextView status=label(detail,"正在检查…",12,MUTE,2);
            probes.execute(()->{
                boolean up=reachable(url);
                runOnUiThread(()->{
                    if(isDestroyed() || !box.isShowing())return;
                    status.setText(up?"● 在线":"暂时无法连接");
                    status.setTextColor(up?0xff08785b:MUTE);
                });
            });
            row.addView(detail,new LinearLayout.LayoutParams(0,-2,1));
            TextView edit=label(row,"编辑",14,0xff1958d3,0);
            edit.setGravity(Gravity.CENTER);
            edit.setLayoutParams(new LinearLayout.LayoutParams(dp(56),dp(48)));
            edit.setOnClickListener(v->{box.dismiss();edit(url);});
            row.setOnClickListener(v->{box.dismiss();switchTo(url);});
            body.addView(row);
        }
        box.show();
    }
    private void edit(String url) {
        boolean add=url==null;
        LinearLayout form=new LinearLayout(this);
        form.setOrientation(LinearLayout.VERTICAL);
        form.setPadding(dp(22),dp(10),dp(22),0);
        EditText number=new EditText(this);
        if(add){
            label(form,"输入新电脑上显示的 12 位编号。连接后，再用这台电脑的配对码授权。",14,MUTE,0);
            number.setInputType(android.text.InputType.TYPE_CLASS_NUMBER);
            number.setHint("电脑编号");
            form.addView(number);
        }else label(form,ComputerBook.shortLabel(url),14,MUTE,0);
        EditText name=new EditText(this);
        name.setSingleLine(true);
        name.setHint("备注名，如办公室");
        if(!add)name.setText(book.names.get(url));
        form.addView(name);
        android.app.AlertDialog.Builder builder=new android.app.AlertDialog.Builder(this)
            .setTitle(add?"添加电脑":"编辑电脑").setView(form)
            .setNegativeButton("取消",null).setPositiveButton(add?"连接":"保存",null);
        if(!add && !RELAY.equals(url)){
            builder.setNeutralButton("移除",(d,i)->forget(url));
        }
        android.app.AlertDialog dialog=builder.create();
        dialog.show();
        dialog.getButton(-1).setOnClickListener(v->{
            String next=add?ComputerBook.address(number.getText().toString()):url;
            if(next==null){number.setError("请核对 12 位电脑编号");return;}
            if(add && book.names.containsKey(next)){number.setError("这台电脑已添加，请从列表选择");return;}
            String value=name.getText().toString().trim();
            if(add && value.isEmpty())value="电脑 "+ComputerBook.number(next).substring(8);
            if(!ComputerBook.valid(value)){name.setError("请输入 1 到 24 个字符的备注名");return;}
            for(String key:book.names.keySet())if(!key.equals(next) && value.equals(book.names.get(key))){
                name.setError("请换一个容易区分的名称");return;
            }
            book.names.put(next,value);
            getPreferences(MODE_PRIVATE).edit().putString(ComputerBook.PREFIX+next,value).apply();
            dialog.dismiss();
            title();
            if(add)switchTo(next);
        });
    }
    private void forget(String url) {
        if(url.equals(endpoint)){message("请先切换到其他电脑，再移除这台电脑");return;}
        if(drafts.containsKey(url)){message("请先切回这台电脑，处理未发送的草稿");return;}
        new android.app.AlertDialog.Builder(this).setTitle("移除“"+book.names.get(url)+"”？")
            .setMessage("只从列表移除，保留配对和电脑上的会话。要撤销授权，请先在该电脑的连接详情中退出配对。")
            .setNegativeButton("取消",null).setPositiveButton("移除",(d,i)->{
                book.names.remove(url);
                getPreferences(MODE_PRIVATE).edit().remove(ComputerBook.PREFIX+url).apply();
            }).show();
    }
    private boolean occupied(){
        return progress!=null || pendingFile!=null || pendingAttachments!=null;
    }
    private void switchTo(String next){
        if(changing || endpoint.equals(next) || (!book.names.containsKey(next) &&
                (previous.isEmpty() || !previous.equals(next))))return;
        if(occupied()){message("请先完成当前操作");return;}
        if(failed || !endpoint.equals(view.getUrl())){activate(next,false);return;}
        changing=true;
        WebView source=view;
        source.evaluateJavascript(
            "(()=>{try{if(typeof window.codexSwitchState==='function')return window.codexSwitchState();if(busy||preparing||applying)return 2;return input.value||pendingAttachments.length||choice||drafts.size?1:0;}catch(e){return 0}})()",
            result->{
                changing=false;
                if(isDestroyed() || view!=source)return;
                if(occupied() || "2".equals(result)){message("请先完成当前操作，再切换电脑");return;}
                boolean keep="1".equals(result);
                if(keep && drafts.size()>=3 && !drafts.containsKey(next)){
                    message("已有三台电脑保留草稿，请先处理一台的草稿");return;
                }
                activate(next,keep);
            });
    }
    private void activate(String next,boolean keep){
        root.removeCallbacks(retry);
        root.removeAllViews();
        CookieManager.getInstance().flush();
        if(keep){
            view.onPause();
            drafts.put(endpoint,view);
        } else {
            view.stopLoading();
            view.destroy();
        }
        endpoint=next;
        title();
        getPreferences(MODE_PRIVATE).edit().putString("url",endpoint).putString("previous",previous).apply();
        retryDelay=2000;
        failed=false;
        view=drafts.remove(endpoint);
        if(view==null)connect();
        else {
            root.addView(view);
            view.onResume();
            view.evaluateJavascript("typeof wake==='function' && wake()",null);
        }
    }
    private int dp(int n) {return Math.round(getResources().getDisplayMetrics().density*n);}
    private GradientDrawable surface(int color) {
        GradientDrawable g=new GradientDrawable();g.setColor(color);g.setCornerRadius(dp(16));return g;
    }
    private TextView label(LinearLayout parent, String value, int size, int color, int gap) {
        TextView t=new TextView(this);t.setText(value);t.setTextSize(size);t.setTextColor(color);
        t.setLineSpacing(0,1.18f);t.setPadding(0,dp(gap),0,0);parent.addView(t);return t;
    }
    private void reconnectScreen() {
        root.removeCallbacks(retry);
        root.removeAllViews();
        ScrollView screen=new ScrollView(this);screen.setBackgroundColor(PAPER);
        LinearLayout body=new LinearLayout(this);body.setOrientation(LinearLayout.VERTICAL);
        body.setPadding(dp(24),dp(20),dp(24),dp(32));screen.addView(body);root.addView(screen);
        TextView brand=label(body,"Codex Mobile",19,INK,0);brand.setTypeface(null,Typeface.BOLD);
        android.graphics.drawable.Drawable logo=getDrawable(R.drawable.icon);logo.setBounds(0,0,dp(32),dp(32));
        brand.setCompoundDrawables(logo,null,null,null);brand.setCompoundDrawablePadding(dp(10));
        ImageView scene=new ImageView(this);scene.setImageResource(R.drawable.horizon);scene.setAdjustViewBounds(true);
        scene.setScaleType(ImageView.ScaleType.FIT_CENTER);scene.setBackground(surface(PAPER));scene.setClipToOutline(true);
        LinearLayout.LayoutParams art=new LinearLayout.LayoutParams(-1,-2);art.topMargin=dp(32);body.addView(scene,art);
        label(body,"正在重新连接",28,INK,26).setTypeface(null,Typeface.BOLD);
        label(body,!legacy(endpoint)?"可从顶部切换到其他电脑。请确认电脑已联网且没有休眠。网络恢复后会自动连接。":"旧入口暂时无法连接。也可直接进入新入口，用电脑上 bash start.sh migrate 生成的迁移码完成切换。",15,MUTE,10);
        label(body,endpoint,13,GREEN,18);
        Button action=new Button(this);action.setText("立即重试");action.setTextColor(0xffffffff);
        action.setBackground(surface(GREEN));action.setTextSize(16);action.setAllCaps(false);
        LinearLayout.LayoutParams params=new LinearLayout.LayoutParams(-1,dp(54));params.topMargin=dp(18);body.addView(action,params);
        action.setOnClickListener(v->load());
        if(legacy(endpoint)){
            TextView edit=label(body,"直接进入自有服务器",15,GREEN,22);
            edit.setGravity(Gravity.CENTER);edit.setOnClickListener(v->switchTo(RELAY));
        }
    }
    @SuppressWarnings("SetJavaScriptEnabled")
    private void connect(){
        view=new WebView(this);view.setBackgroundColor(PAPER);
        WebSettings s=view.getSettings();s.setJavaScriptEnabled(true);s.setAllowFileAccess(false);s.setAllowContentAccess(false);
        // HTML and RPCs are no-store. Only unchanged public assets can use a 304.
        s.setCacheMode(WebSettings.LOAD_DEFAULT);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);s.setGeolocationEnabled(false);
        try {
            String version=getPackageManager().getPackageInfo(getPackageName(),0).versionName;
            s.setUserAgentString(s.getUserAgentString()+" CodexMobileAndroid/"+version+(previous.isEmpty()?"":" CodexPrevious/1"));
        } catch(android.content.pm.PackageManager.NameNotFoundException impossible){
            throw new IllegalStateException(impossible);
        }
        view.setWebChromeClient(new WebChromeClient(){
            @Override public boolean onShowFileChooser(WebView w, ValueCallback<Uri[]> callback, FileChooserParams params){
                if(w!=view || failed || !endpoint.equals(w.getUrl()) || pendingAttachments!=null) return false;
                boolean photos=false;
                for(String type:params.getAcceptTypes()){
                    if(type.startsWith("image/")){photos=true;break;}
                }
                Intent pick=new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                    .setType(photos?"image/*":"*/*")
                    .putExtra(Intent.EXTRA_ALLOW_MULTIPLE,params.getMode()==FileChooserParams.MODE_OPEN_MULTIPLE);
                if(photos)pick.putExtra(Intent.EXTRA_MIME_TYPES,new String[]{"image/png","image/jpeg","image/webp","image/gif"});
                pendingAttachments=callback;
                try {startActivityForResult(pick,PICK_ATTACHMENTS);}
                catch(android.content.ActivityNotFoundException e){
                    finishAttachments(null);
                    Toast.makeText(MainActivity.this,"未找到系统文件选择器",Toast.LENGTH_SHORT).show();
                }
                return true;
            }
        });
        CookieManager.getInstance().setAcceptThirdPartyCookies(view,false);
        view.setWebViewClient(new WebViewClient(){
            @Override public boolean shouldOverrideUrlLoading(WebView w,WebResourceRequest r){
                if(w!=view)return true;
                if(endpoint.equals(r.getUrl().toString()))return false;
                Uri uri=r.getUrl();
                if(r.isForMainFrame() && r.hasGesture() && w==view && !failed && endpoint.equals(w.getUrl())){
                    if(endpoint.equals(previous) && RELAY.equals(uri.toString())){
                        root.post(()->switchTo(RELAY));return true;
                    }
                    if(RELAY.equals(endpoint) && (RELAY+"previous-entry").equals(uri.toString())){
                        root.post(()->switchTo(previous));return true;
                    }
                }
                if(uri.toString().startsWith(endpoint+"files/")){
                    if(r.isForMainFrame() && r.hasGesture() && w==view && !failed && endpoint.equals(w.getUrl())
                            && uri.getEncodedPath().matches("/files/download/[0-9a-f]{40}")){
                        chooseDestination(uri);
                    }
                    return true;
                }
                String scheme=r.getUrl().getScheme();
                if(r.isForMainFrame() && r.hasGesture() && ("https".equals(scheme)||"http".equals(scheme))){
                    try{startActivity(new android.content.Intent(android.content.Intent.ACTION_VIEW,r.getUrl()));}
                    catch(android.content.ActivityNotFoundException ignored){Toast.makeText(MainActivity.this,"未找到浏览器",Toast.LENGTH_SHORT).show();}
                }
                return true;
            }
            @Override public void onReceivedError(WebView w,WebResourceRequest r,WebResourceError e){if(w==view && r.isForMainFrame()) disconnected();}
            @Override public void onReceivedHttpError(WebView w,WebResourceRequest r,WebResourceResponse e){if(w==view && r.isForMainFrame()) disconnected();}
            @Override public void onPageFinished(WebView w,String url){if(!failed && w==view && endpoint.equals(url))retryDelay=2000;}
        });
        load();
    }
    private void message(String text){Toast.makeText(this,text,Toast.LENGTH_LONG).show();}
    private void chooseDestination(Uri uri){
        if(pendingFile!=null || progress!=null){message("请先完成当前下载");return;}
        String name=uri.getQueryParameter("name");
        if(name==null || name.isEmpty() || name.length()>255 || name.startsWith(".")
                || name.contains("/") || name.contains("\\"))return;
        pendingFile=endpoint+uri.getEncodedPath().substring(1);
        Intent save=new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
            .setType("application/octet-stream").putExtra(Intent.EXTRA_TITLE,name);
        try{startActivityForResult(save,SAVE_FILE);}
        catch(android.content.ActivityNotFoundException e){pendingFile=null;message("未找到系统文件选择器");}
    }
    private void downloadFile(String url,Uri destination){
        String cookie=CookieManager.getInstance().getCookie(url);
        if(cookie==null || cookie.isEmpty()){message("请先连接并配对电脑");return;}
        canceled=false;
        progress=new ProgressDialog(this);
        progress.setTitle("下载到手机");
        progress.setProgressStyle(ProgressDialog.STYLE_HORIZONTAL);
        progress.setMax(100);
        progress.setCancelable(false);
        progress.setButton(android.content.DialogInterface.BUTTON_NEGATIVE,"取消",(d,i)->canceled=true);
        progress.show();
        new Thread(()->{
            HttpsURLConnection c=null;
            boolean complete=false;
            try{
                c=(HttpsURLConnection)new URL(url).openConnection();
                c.setInstanceFollowRedirects(false);
                c.setUseCaches(false);
                c.setConnectTimeout(15000);c.setReadTimeout(30000);
                c.setRequestProperty("Cookie",cookie);
                c.setRequestProperty("Accept-Encoding","identity");
                if(c.getResponseCode()!=200 || !"application/octet-stream".equals(c.getContentType()))throw new IOException();
                long size=c.getContentLengthLong(), total=0;
                if(size<0 || canceled)throw new IOException();
                try(InputStream in=c.getInputStream();OutputStream out=getContentResolver().openOutputStream(destination,"wt")){
                    if(out==null)throw new IOException();
                    byte[] buf=new byte[65536];int n,last=-1;
                    while(!canceled && (n=in.read(buf))!=-1){
                        out.write(buf,0,n);total+=n;
                        final int percent=(int)(100.0*total/Math.max(1L,size));
                        if(percent!=last){
                            last=percent;
                            runOnUiThread(()->{if(progress!=null)progress.setProgress(percent);});
                        }
                    }
                }
                complete=!canceled && total==size;
            }catch(IOException|RuntimeException e){complete=false;}
            finally{if(c!=null)c.disconnect();}
            final boolean saved=complete;
            runOnUiThread(()->{
                if(progress!=null){progress.dismiss();progress=null;}
                if(!isDestroyed())message(saved?"文件已保存":(canceled?"已取消，文件可能不完整":"下载失败，文件可能不完整，请重新打开文件下载"));
            });
        },"ComputerFile").start();
    }
    private void finishAttachments(Uri[] result){
        ValueCallback<Uri[]> cb=pendingAttachments;
        pendingAttachments=null;
        if(cb!=null) cb.onReceiveValue(result);
    }
    @Override protected void onActivityResult(int request,int result,Intent data){
        super.onActivityResult(request,result,data);
        if(request==SAVE_FILE){
            String url=pendingFile;pendingFile=null;
            Uri target=data==null?null:data.getData();
            if(result==RESULT_OK && url!=null && target!=null && "content".equals(target.getScheme())
                    && !failed && view!=null && endpoint.equals(view.getUrl()))downloadFile(url,target);
            return;
        }
        if(request!=PICK_ATTACHMENTS || pendingAttachments==null) return;
        if(result!=RESULT_OK || data==null || failed || !endpoint.equals(view.getUrl())){finishAttachments(null);return;}
        ClipData clip=data.getClipData();
        int count=clip==null?1:clip.getItemCount();
        if(count>6){
            Toast.makeText(this,"每次最多发送 6 个附件",Toast.LENGTH_SHORT).show();
            finishAttachments(null);return;
        }
        ArrayList<Uri> items=new ArrayList<>();
        for(int i=0;i<count;i++){
            Uri uri=clip==null?data.getData():clip.getItemAt(i).getUri();
            if(uri==null || !"content".equals(uri.getScheme())){finishAttachments(null);return;}
            items.add(uri);
        }
        finishAttachments(items.toArray(new Uri[0]));
    }
    private void disconnected(){
        if(failed)return;failed=true;finishAttachments(null);reconnectScreen();
        root.postDelayed(retry,retryDelay);retryDelay=Math.min(15000,retryDelay*2);
    }
    private void load(){
        root.removeCallbacks(retry);failed=false;root.removeAllViews();root.addView(view);view.loadUrl(endpoint);
    }
    @Override public void onBackPressed(){
        if(view==null||failed){moveTaskToBack(true);return;}
        view.evaluateJavascript("typeof window.codexBack==='function' && window.codexBack()",v->{if(!"true".equals(v))moveTaskToBack(true);});
    }
    @Override protected void onResume(){super.onResume();foreground=true;if(view!=null){view.onResume();if(failed)load();}}
    @Override protected void onPause(){foreground=false;if(view!=null){view.onPause();CookieManager.getInstance().flush();}super.onPause();}
    @Override protected void onDestroy(){
        canceled=true;
        for(WebView parked:drafts.values())parked.destroy();
        drafts.clear();
        if(progress!=null){progress.dismiss();progress=null;}
        finishAttachments(null);root.removeCallbacks(retry);root.removeAllViews();if(view!=null){view.destroy();view=null;}super.onDestroy();
    }
}
