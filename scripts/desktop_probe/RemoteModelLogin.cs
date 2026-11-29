// SPDX-License-Identifier: MIT
using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Text.Json;
using System.Web;

namespace Qiban.DesktopProbe;

// Linux owns the verifier and token exchange. The system browser returns to
// the same loopback URI on Windows; relay only this pending authorization.
internal sealed class RemoteModelLogin : IDisposable
{
    private CancellationTokenSource? current;
    private TcpListener? activeListener;

    internal Task OpenAsync(string url, RemoteManagementTransport transport)
    {
        var authorize = ProbeWindow.ModelLoginUri(url);
        var query = HttpUtility.ParseQueryString(authorize.Query);
        if (authorize.Host != "auth.openai.com" || authorize.AbsolutePath != "/api/accounts/authorize"
            || query.GetValues("redirect_uri")?.Length != 1 || query.GetValues("state")?.Length != 1
            || string.IsNullOrEmpty(query["state"])
            || !Uri.TryCreate(query["redirect_uri"], UriKind.Absolute, out var callback)
            || callback.AbsoluteUri != $"http://127.0.0.1:{callback.Port}/auth/callback"
            || callback.Port is < 1024 or > 65535)
            throw new IOException("model_login_origin");
        Dispose();
        var listener = new TcpListener(IPAddress.Loopback, callback.Port) { ExclusiveAddressUse = true };
        try { listener.Start(4); }
        catch (SocketException error) { throw new IOException("remote_callback_port_in_use", error); }
        var timeout = new CancellationTokenSource(TimeSpan.FromMinutes(10));
        current = timeout;
        activeListener = listener;
        try {
            Process.Start(new ProcessStartInfo(authorize.AbsoluteUri) { UseShellExecute = true })?.Dispose();
        }
        catch {
            listener.Stop(); current = null; activeListener = null; timeout.Dispose(); throw;
        }
        _ = Receive(listener, callback, query["state"]!, transport, timeout);
        return Task.CompletedTask;
    }

    private static async Task<string?> RequestPath(NetworkStream stream, Uri callback, string state, CancellationToken token)
    {
        // Bound all HTTP headers combined as well as the time a browser can hold the socket.
        byte[] bytes = new byte[24576];
        int length = 0;
        while (length < bytes.Length) {
            int read = await stream.ReadAsync(bytes.AsMemory(length), token);
            if (read == 0) return null;
            length += read;
            if (bytes.AsSpan(0, length).IndexOf("\r\n\r\n"u8) >= 0) break;
        }
        var lines = Encoding.ASCII.GetString(bytes, 0, length).Split("\r\n");
        var request = lines[0].Split(' ');
        if (!lines.Contains("") || request.Length != 3 || request[0] != "GET" || request[2] != "HTTP/1.1"
            || !request[1].StartsWith("/auth/callback?", StringComparison.Ordinal) || request[1].Length > 16000
            || !lines.Any(s => s.Equals("Host: " + callback.Authority, StringComparison.OrdinalIgnoreCase)))
            return null;
        var fields = HttpUtility.ParseQueryString(request[1][request[1].IndexOf('?')..]);
        return fields.GetValues("state")?.Length == 1 && fields["state"] == state ? request[1] : null;
    }

    private static async Task Receive(TcpListener listener, Uri callback, string state,
        RemoteManagementTransport transport, CancellationTokenSource timeout)
    {
        try {
            while (!timeout.IsCancellationRequested) {
                using var socket = await listener.AcceptTcpClientAsync(timeout.Token);
                using var stream = socket.GetStream();
                using var readTime = CancellationTokenSource.CreateLinkedTokenSource(timeout.Token);
                readTime.CancelAfter(TimeSpan.FromSeconds(4));
                string? path;
                try { path = await RequestPath(stream, callback, state, readTime.Token); }
                catch (Exception e) when (e is IOException or OperationCanceledException) { continue; }
                bool success = false;
                if (path is not null) {
                    try {
                        var result = await transport.CallAsync(JsonSerializer.SerializeToElement(new {
                            action = "management", operation = "linux.model_callback",
                            request_id = Guid.NewGuid().ToString("N"), arguments = new { path }
                        }), timeout.Token);
                        success = result.TryGetProperty("ok", out var ok) && ok.ValueKind == JsonValueKind.True;
                    }
                    catch (Exception e) when (e is IOException or OperationCanceledException) { }
                }
                var text = success ? "授权信息已交给栖伴。请回到控制台查看账号状态。" : "此回调未被接受。请回到栖伴查看登录状态。";
                byte[] body = Encoding.UTF8.GetBytes(text);
                var headers = "HTTP/1.1 " + (success ? "200 OK" : "400 Bad Request") +
                    "\r\nContent-Type: text/plain; charset=utf-8\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nConnection: close\r\nContent-Length: " + body.Length + "\r\n\r\n";
                try {
                    await stream.WriteAsync(Encoding.ASCII.GetBytes(headers), timeout.Token);
                    await stream.WriteAsync(body, timeout.Token);
                }
                catch (IOException) { }
                if (path is not null) return;
            }
        }
        catch (Exception e) when (e is OperationCanceledException or SocketException or ObjectDisposedException) { }
        finally { listener.Stop(); timeout.Dispose(); }
    }

    public void Dispose()
    {
        var previous = Interlocked.Exchange(ref current, null);
        try { previous?.Cancel(); } catch (ObjectDisposedException) { }
        Interlocked.Exchange(ref activeListener, null)?.Stop();
    }
}
