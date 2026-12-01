// SPDX-License-Identifier: MIT
using System.Diagnostics;
using System.Text.Json;

namespace Qiban.DesktopProbe;

internal sealed class DesktopConnectionDialog : Form
{
    readonly TextBox host = new(), user = new(), key = new(), knownHosts = new();
    readonly NumericUpDown port = new() { Minimum = 1, Maximum = 65535, Value = 22 };
    readonly Label notice = new() { AutoSize = true, ForeColor = Color.Firebrick };
    string? selected;

    DesktopConnectionDialog(bool remoteOnly)
    {
        Text = "栖伴 · 选择连接";
        ClientSize = new Size(550, 380);
        MinimumSize = new Size(480, 380);
        StartPosition = FormStartPosition.CenterScreen;
        Font = new Font("Microsoft YaHei UI", 10);
        var grid = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 3, RowCount = 9, Padding = new Padding(16) };
        grid.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
        grid.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        grid.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
        Controls.Add(grid);
        var title = new Label { Text = "连接 Linux 服务器", AutoSize = true };
        grid.Controls.Add(title, 0, 0); grid.SetColumnSpan(title, 3);
        void Row(string label, Control field, int row)
        {
            grid.Controls.Add(new Label { Text = label, AutoSize = true, Anchor = AnchorStyles.Left }, 0, row);
            field.Dock = DockStyle.Fill; grid.Controls.Add(field, 1, row);
        }
        Row("主机", host, 1); Row("SSH 端口", port, 2); Row("Linux 管理账号", user, 3);
        Row("SSH 私钥文件", key, 4); Row("已核对的 known_hosts", knownHosts, 5);
        foreach (var (box, row) in new[] { (key, 4), (knownHosts, 5) })
        {
            var browse = new Button { Text = "选择…", AutoSize = true };
            browse.Click += (_, _) => { using var pick = new OpenFileDialog { CheckFileExists = true };
                if (pick.ShowDialog(this) == DialogResult.OK) box.Text = pick.FileName; };
            grid.Controls.Add(browse, 2, row);
        }
        grid.Controls.Add(notice, 0, 6); grid.SetColumnSpan(notice, 3);
        var buttons = new FlowLayoutPanel { AutoSize = true, Dock = DockStyle.Fill };
        grid.Controls.Add(buttons, 0, 7); grid.SetColumnSpan(buttons, 3);
        if (!remoteOnly)
        {
            var local = new Button { Text = "打开本机", AutoSize = true, DialogResult = DialogResult.OK };
            buttons.Controls.Add(local); AcceptButton = local;
        }
        var saved = new Button { Text = "打开连接文件…", AutoSize = true };
        saved.Click += (_, _) => {
            using var open = new OpenFileDialog { Title = "选择 SSH 连接文件", Filter = "JSON 连接文件|*.json", CheckFileExists = true };
            if (open.ShowDialog(this) == DialogResult.OK) { selected = open.FileName; DialogResult = DialogResult.OK; }
        };
        buttons.Controls.Add(saved);
        var connect = new Button { Text = "保存并连接…", AutoSize = true };
        connect.Click += (_, _) => SaveProfile(); buttons.Controls.Add(connect);
    }

    void SaveProfile()
    {
        if (string.IsNullOrWhiteSpace(host.Text) || string.IsNullOrWhiteSpace(user.Text) ||
            !File.Exists(key.Text) || !File.Exists(knownHosts.Text))
        { notice.Text = "请填写主机和账号，并选择相应的私钥和主机校验文件。"; return; }
        using var save = new SaveFileDialog { Title = "保存 SSH 连接设置", FileName = "qiban-connection.json",
            Filter = "JSON 连接文件|*.json", AddExtension = true, DefaultExt = "json", OverwritePrompt = true };
        if (save.ShowDialog(this) != DialogResult.OK) return;
        try
        {
            var config = new { host = host.Text.Trim(), port = (int)port.Value, user = user.Text.Trim(),
                identity_file = Path.GetFullPath(key.Text), known_hosts = Path.GetFullPath(knownHosts.Text) };
            var destination = Path.GetFullPath(save.FileName);
            if (new[]{ config.identity_file, config.known_hosts }.Contains(destination, StringComparer.OrdinalIgnoreCase))
            { notice.Text = "连接设置需要单独保存为 JSON 文件。"; return; }
            File.WriteAllText(destination, JsonSerializer.Serialize(config, new JsonSerializerOptions { WriteIndented = true }));
            selected = destination; DialogResult = DialogResult.OK;
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or ArgumentException)
        { notice.Text = "连接文件未能保存，请检查路径与写入权限。"; }
    }

    internal static bool SelectMode(string[] args, out string? profile)
    {
        profile = null;
        var index = Array.IndexOf(args, "--remote-profile");
        if (index >= 0)
        {
            if (index+1 >= args.Length || !File.Exists(args[index+1])) return false;
            profile = Path.GetFullPath(args[index+1]); return true;
        }
        bool remoteOnly = args.Contains("--remote");
        if (args.Length != 0 && !remoteOnly && !args.Contains("--choose-connection")) return true;
        using var dialog = new DesktopConnectionDialog(remoteOnly);
        if (dialog.ShowDialog() != DialogResult.OK) return false;
        profile = dialog.selected; return true;
    }

    internal static void Launch()
    {
        var info = new ProcessStartInfo(Environment.ProcessPath!) { UseShellExecute = false };
        info.ArgumentList.Add("--choose-connection");
        Process.Start(info)?.Dispose();
    }

}
