// SPDX-License-Identifier: MIT
using System.Diagnostics;
using System.Text.Json;

namespace Qiban.DesktopProbe;

internal sealed partial class ProbeWindow
{
    bool IsRemote => Program.RemoteProfile is not null;
    string remoteState = "stopped", remoteDetail = "";
    RemoteManagementTransport? remote;
    RemoteModelLogin? remoteLogin;
    readonly AsyncLocal<RemoteManagementTransport?> receivingSession = new();
    readonly Label remoteLabel = new() { AutoSize = true, Margin = new Padding(9, 7, 8, 0) };
    readonly Button remoteToggle = new() { Text = "连接", AutoSize = true };
    readonly FlowLayoutPanel connectionBar = new() { AutoSize = true, Dock = DockStyle.Fill, Margin = Padding.Empty, Padding = new Padding(4, 2, 4, 2) };
    bool ReadyForManagement => IsRemote ? remoteState=="ready" && remote is not null :
        Program.ManagedInstall && component.State=="ready" && backend is {HasExited:false};

    void SetUpConnectionBar()
    {
        var choose = new Button { Text = "其他连接…", AutoSize = true };
        choose.Click += (_, _) => DesktopConnectionDialog.Launch();
        remoteToggle.Click += async (_, _) => {
            if(remote is null) await ConnectRemote();
            else DisconnectRemote();
        };
        connectionBar.Controls.AddRange([remoteLabel, remoteToggle, choose]);
        var layout = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = 2 };
        layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        layout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        var content = new Panel { Dock = DockStyle.Fill, Margin = Padding.Empty };
        content.Controls.Add(fallback);
        content.Controls.Add(view);
        layout.Controls.Add(connectionBar, 0, 0);
        layout.Controls.Add(content, 0, 1);
        Controls.Add(layout);
        ShowConnection();
    }

    void ShowConnection()
    {
        string profile=Program.RemoteTargetDisplay!;
        remoteLabel.Text = remoteState switch {
            "starting" => $"正在连接 {profile}…",
            "ready" => $"远程工作台 · {profile} · 已连接",
            "failed" => $"远程工作台 · {profile} · 连接失败",
            _ => $"远程工作台 · {profile} · 已断开"
        };
        remoteToggle.Text=remote is null?"连接":"断开";
        if (view.CoreWebView2 is not null)
        {
            bool online=remoteState=="ready";
            view.Visible=online;
            fallback.Visible=!online;
            fallback.Text=remoteState switch {
                "starting"=>"正在验证主机身份并连接管理服务……",
                "failed"=>remoteDetail,
                _=>"已断开管理连接。服务器继续运行。"
            };
            if(online)view.BringToFront();else fallback.BringToFront();
        }
        PublishService();
    }

    static string RemoteFailure(Exception error) => error.Message switch {
        "host_key" or "remote_host_key" => "SSH 主机身份校验失败。请核对服务器指纹和 known_hosts 文件。",
        "remote_auth_failed" => "SSH 认证失败。请核对账号、私钥及 SSH 代理。",
        "remote_management_user_required" => "请选择 Linux 服务的管理账号。只读状态账号可在原只读控制台使用。",
        "remote_profile_invalid" or "remote_host_invalid" or "remote_port_invalid" => "连接文件的主机、端口或账号格式无效。",
        "remote_profile_file_unavailable" => "找不到连接文件指定的本机私钥或 known_hosts，请重新选择。",
        "remote_openssh_missing" => "本机缺少 OpenSSH 客户端。",
        "remote_service_unavailable" or "remote_management_protocol" => "服务器的栖伴管理入口不可用，请核对安装版本与 SSH 管理账号。",
        "remote_result_unknown" => "连接中断，上一次操作的结果尚未确认。请重连后核对服务器上的记录。",
        "remote_busy" => "服务器已经有一个活动管理窗口，请先断开该窗口后再连接。",
        "remote_disabled" => "服务器尚未允许远程管理。请在 Linux 应用中开启「允许 SSH 远程管理」，然后重新连接。",
        "remote_connect_timeout" => "连接服务器超时，请核对地址、SSH 端口与网络。",
        _ => "远程管理连接未建立或已中断。请核对 SSH 账号、主机密钥、网络和服务器管理入口。"
    };

    async Task ConnectRemote()
    {
        if(exiting || remote is not null)return;
        RemoteManagementTransport? connecting=null;
        try
        {
            connecting=new RemoteManagementTransport(Program.RemoteProfile!);
            remoteLogin=new RemoteModelLogin();
            remote=connecting;remoteState="starting";ShowConnection();
            var response=await connecting.CallAsync(JsonSerializer.SerializeToElement(new{action="management",
                operation="session.status",arguments=new{},request_id=Guid.NewGuid().ToString("N")}),lifetime.Token);
            if(!ReferenceEquals(connecting,remote))return;
            if(!response.GetProperty("ok").GetBoolean()) throw new IOException(
                response.TryGetProperty("error",out var code) && code.ValueKind==JsonValueKind.String &&
                code.GetString()=="remote_disabled" ? "remote_disabled" : "remote_handshake");
            remoteState="ready";remoteDetail=""; ShowConnection();
        }
        catch(Exception error) when(error is IOException or InvalidDataException or OperationCanceledException or ArgumentException or JsonException or UnauthorizedAccessException or TimeoutException or InvalidOperationException or KeyNotFoundException or System.ComponentModel.Win32Exception)
        {
            if(ReferenceEquals(connecting,remote))DisconnectRemote(RemoteFailure(error));
        }
    }

    void DisconnectRemote(string detail="")
    {
        controlEpoch++;
        remoteLogin?.Dispose();remoteLogin=null;
        var previous=remote;remote=null;previous?.Dispose();
        remoteDetail=detail;remoteState=detail.Length==0?"stopped":"failed";
        portablePending=false;
        if(!exiting)
        {
            ShowConnection();
            if(loaded && view.CoreWebView2 is not null)
            {
                Post(new {type="management_error",message="远程连接已中断。请重新连接后核对最后一次操作的结果。"});
                loaded=false;view.CoreWebView2.Reload();
            }
        }
    }

    internal static Uri ModelLoginUri(string? url)
    {
        if(!Uri.TryCreate(url,UriKind.Absolute,out var uri) || uri.Scheme!="https" || uri.Port!=443
            || uri.UserInfo!="" || uri.Host is not ("auth.openai.com" or "chatgpt.com"))
            throw new IOException("model_login_origin");
        return uri;
    }

    Task<JsonElement> CallInstance(Process? localServer,JsonElement request)
    {
        if(!IsRemote) return StorageComponent.Call(pipeName+"-storage",localServer??throw new IOException("management_unavailable"),request);
        var session=receivingSession.Value;
        if(!ReadyForManagement || session is null || !ReferenceEquals(session,remote))throw new IOException("management_session_changed");
        return new RemoteDesktopFiles(async packet=>{
            if(!ReferenceEquals(remote,session))throw new IOException("management_session_changed");
            JsonElement response;
            try{response=await session.CallAsync(packet,lifetime.Token);}
            catch(Exception error) when(error is IOException or OperationCanceledException or TimeoutException)
            {
                if(ReferenceEquals(remote,session))DisconnectRemote(RemoteFailure(error));
                throw new IOException("management_connection_lost",error);
            }
            if(!ReferenceEquals(remote,session))throw new IOException("management_session_changed");
            if(response.TryGetProperty("error",out var code) && code.ValueKind==JsonValueKind.String && code.GetString()=="remote_disabled")
            {
                DisconnectRemote(RemoteFailure(new IOException("remote_disabled")));
                throw new IOException("remote_disabled");
            }
            return response;
        }).Call(request);
    }

    async Task RemoteSmoke(string output)
    {
        try
        {
            await Until(()=>Task.FromResult(loaded),30000);
            if(!ReadyForManagement)
            {
                File.WriteAllText(output,JsonSerializer.Serialize(new{ok=false,state=remoteState,detail=remoteDetail}));
                Result=1;return;
            }
            var toolbar = connectionBar.RectangleToScreen(connectionBar.ClientRectangle);
            var page = view.RectangleToScreen(view.ClientRectangle);
            if (!view.Visible || page.Top < toolbar.Bottom || page.Height <= 0)
                throw new InvalidOperationException("remote_page_layout");
            if(Program.RemoteFixtureSmoke){await RemoteFixtureSmoke(output);return;}
            // Exercise the same JS -> WebView message -> SSH -> WebView reply channel as normal pages.
            await view.CoreWebView2.ExecuteScriptAsync("""
                (()=>{window.remoteSmoke={};for(const op of ['session.status','runtime.status']){
                  const id=crypto.randomUUID().replaceAll('-','');
                  function seen({data}){if(data.type==='management'&&data.request_id===id){
                    window.remoteSmoke[op]=data.response.ok===true;chrome.webview.removeEventListener('message',seen);}}
                  chrome.webview.addEventListener('message',seen);
                  chrome.webview.postMessage({action:'management',operation:op,arguments:{},request_id:id});
                }})()
                """);
            await Until(()=>JsBool("Object.keys(window.remoteSmoke||{}).length===2"),40000);
            string result=await view.CoreWebView2.ExecuteScriptAsync("window.remoteSmoke");
            File.WriteAllText(output,result);
            if(!await JsBool("Object.values(window.remoteSmoke).every(Boolean)")) Result=1;
        }
        catch(Exception error)
        {
            File.WriteAllText(output,JsonSerializer.Serialize(new {ok=false,error=error.GetType().Name}));
            Result=1;
        }
        finally{Exit();}
    }
}
