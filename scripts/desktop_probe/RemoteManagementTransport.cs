// SPDX-License-Identifier: MIT
using System.Diagnostics;
using System.Globalization;
using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace Qiban.DesktopProbe;

// One authenticated SSH channel owns exactly one server application session.
// After a broken frame the peer may already have committed a write. Only an
// explicit reconnect can create another session; never replay the request.
internal sealed class RemoteManagementTransport : IDisposable
{
    private const int FrameLimit = 16 * 1024 * 1024;
    private readonly SemaphoreSlim gate = new(1);
    private readonly CancellationTokenSource closed = new();
    private readonly ProcessStartInfo start;
    private readonly byte[] readBuffer = new byte[16384];
    private Process? child;
    private Task<string>? sshError;
    private int bufferedStart, bufferedEnd;
    private bool failed;

    internal RemoteManagementTransport(string profilePath)
    {
        string file = LocalFile(profilePath);
        using var stream = File.OpenRead(file);
        if (stream.Length > 65536) throw new InvalidDataException("remote_profile_invalid");
        using var json = JsonDocument.Parse(stream);
        var p = json.RootElement;
        string Field(string key) => p.TryGetProperty(key, out var v) && v.ValueKind == JsonValueKind.String
            && !string.IsNullOrWhiteSpace(v.GetString()) ? v.GetString()! : throw new InvalidDataException("remote_profile_invalid");
        string host = Field("host"), user = Field("user");
        if (host.Length > 253 || (!IPAddress.TryParse(host, out _) && !host.Split('.').All(label =>
            Regex.IsMatch(label, @"\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\z"))))
            throw new InvalidDataException("remote_host_invalid");
        if (!Regex.IsMatch(user, @"\A[a-zA-Z_][a-zA-Z0-9_.-]{0,63}\z") || user == "qiban-status")
            throw new InvalidDataException("remote_management_user_required");
        if (!p.TryGetProperty("port", out var port) || port.ValueKind != JsonValueKind.Number
            || !port.TryGetInt32(out int number) || number is < 1 or > 65535)
            throw new InvalidDataException("remote_port_invalid");
        string Resolve(string key) => LocalFile(Path.Combine(Path.GetDirectoryName(file)!, Field(key)));
        string identity = Resolve("identity_file"), pins = Resolve("known_hosts");
        string ssh = Path.Combine(Environment.SystemDirectory, "OpenSSH", "ssh.exe");
        if (!File.Exists(ssh)) throw new FileNotFoundException("remote_openssh_missing");
        start = new ProcessStartInfo(ssh) {
            UseShellExecute = false, CreateNoWindow = true, RedirectStandardInput = true,
            RedirectStandardOutput = true, RedirectStandardError = true,
        };
        foreach (string arg in new[] {
            "-F", "none", "-T", "-a", "-x", "-o", "BatchMode=yes", "-o", "ConnectionAttempts=1",
            "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=8", "-o", "ServerAliveCountMax=2",
            "-o", "StrictHostKeyChecking=yes", "-o", "GlobalKnownHostsFile=none", "-o", "UpdateHostKeys=no",
            "-o", "VerifyHostKeyDNS=no", "-o", "IdentitiesOnly=yes", "-o", "PreferredAuthentications=publickey",
            "-o", "ClearAllForwardings=yes", "-o", "UserKnownHostsFile=\"" + pins.Replace('\\','/') + "\"",
            "-i", identity, "-p", number.ToString(CultureInfo.InvariantCulture), "-l", user,
            "--", host, "qiban-management", "gateway" })
            start.ArgumentList.Add(arg);
    }

    private static string LocalFile(string value)
    {
        string path = Path.GetFullPath(value);
        if (path.StartsWith(@"\\", StringComparison.Ordinal) || path.Any(c => char.IsControl(c)
            || c is '"' or '%' or '$') || !File.Exists(path))
            throw new InvalidDataException("remote_profile_file_unavailable");
        return path;
    }

    private static async Task<string> DrainError(StreamReader reader)
    {
        var sample = new StringBuilder();
        var block = new char[1024];
        int n;
        while ((n = await reader.ReadAsync(block)) != 0)
            sample.Append(block, 0, Math.Min(n, 4096 - sample.Length));
        string s = sample.ToString();
        if (s.Contains("host key", StringComparison.OrdinalIgnoreCase) || s.Contains("IDENTIFICATION HAS CHANGED"))
            return "remote_host_key";
        if (s.Contains("Permission denied", StringComparison.OrdinalIgnoreCase))
            return "remote_auth_failed";
        if (s.Contains("not found", StringComparison.OrdinalIgnoreCase) || s.Contains("qiban_management_unavailable"))
            return "remote_service_unavailable";
        return "remote_disconnected";
    }

    private async Task<JsonElement> ReadFrame(CancellationToken token)
    {
        using var data = new MemoryStream();
        while (true)
        {
            if (bufferedStart == bufferedEnd) {
                bufferedStart = 0;
                bufferedEnd = await child!.StandardOutput.BaseStream.ReadAsync(readBuffer, token);
                if (bufferedEnd == 0) throw new EndOfStreamException();
            }
            int lf = Array.IndexOf(readBuffer, (byte)10, bufferedStart, bufferedEnd - bufferedStart);
            int count = (lf < 0 ? bufferedEnd : lf) - bufferedStart;
            if (count + data.Length > FrameLimit) throw new InvalidDataException("remote_message_size");
            data.Write(readBuffer, bufferedStart, count);
            bufferedStart += count;
            if (lf < 0) continue;
            bufferedStart++;
            using var doc = JsonDocument.Parse(data.GetBuffer().AsMemory(0, (int)data.Length));
            if (doc.RootElement.ValueKind != JsonValueKind.Object) throw new InvalidDataException("remote_protocol");
            return doc.RootElement.Clone();
        }
    }

    internal async Task<JsonElement> CallAsync(JsonElement request, CancellationToken cancellationToken)
    {
        // Compact JSON even when the caller parsed an indented document.
        byte[] body = JsonSerializer.SerializeToUtf8Bytes(request);
        if (body.Length > FrameLimit) throw new InvalidDataException("remote_message_size");
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(closed.Token, cancellationToken);
        await gate.WaitAsync(deadline.Token);
        bool submitted = false;
        try {
            if (failed) throw new IOException("remote_disconnected");
            if (child is null) {
                child = Process.Start(start) ?? throw new IOException("remote_ssh_start_failed");
                sshError = DrainError(child.StandardError);
                deadline.CancelAfter(TimeSpan.FromSeconds(20));
                var hello = await ReadFrame(deadline.Token);
                if (hello.TryGetProperty("ready", out var ok) && ok.ValueKind == JsonValueKind.False) {
                    string? reason = hello.TryGetProperty("error", out var e) && e.ValueKind == JsonValueKind.String
                        ? e.GetString() : null;
                    throw new InvalidDataException(reason is "remote_busy" or "remote_disabled" ? reason : "remote_service_unavailable");
                }
                if (!hello.TryGetProperty("ready", out var ready) || ready.ValueKind != JsonValueKind.True ||
                    !hello.TryGetProperty("protocol_version", out var v) || v.ValueKind != JsonValueKind.Number ||
                    !v.TryGetInt32(out var version) || version != 1 || !hello.TryGetProperty("service", out var service) ||
                    service.ValueKind != JsonValueKind.String || service.GetString() != "qiban-management")
                    throw new InvalidDataException("remote_management_protocol");
            }
            deadline.CancelAfter(TimeSpan.FromSeconds(StorageComponent.ReplySeconds(request) + 15));
            submitted = true;
            Stream input = child.StandardInput.BaseStream;
            await input.WriteAsync(body, deadline.Token);
            await input.WriteAsync("\n"u8.ToArray(), deadline.Token);
            await input.FlushAsync(deadline.Token);
            return await ReadFrame(deadline.Token);
        }
        catch (Exception ex) {
            failed = true;
            StopChild();
            string code = submitted ? "remote_result_unknown" : ex is InvalidDataException ? ex.Message :
                ex is OperationCanceledException ? "remote_connect_timeout" : await FailureCode();
            throw new IOException(code, ex);
        }
        finally { gate.Release(); }
    }

    private async Task<string> FailureCode()
    {
        if (sshError is null) return "remote_disconnected";
        try { return await sshError.WaitAsync(TimeSpan.FromSeconds(1)); }
        catch { return "remote_disconnected"; }
    }

    private void StopChild()
    {
        try { if (child is { HasExited: false } process) process.Kill(entireProcessTree: true); }
        catch (InvalidOperationException) { }
    }

    public void Dispose()
    {
        closed.Cancel();
        // Defer handle disposal until the active read unwinds, so disconnecting
        // while awaiting a server reply cannot consume a late response elsewhere.
        _ = ReleaseChild();
    }

    private async Task ReleaseChild()
    {
        await gate.WaitAsync();
        try { StopChild(); child?.Dispose(); child = null; }
        finally { gate.Release(); }
    }
}
