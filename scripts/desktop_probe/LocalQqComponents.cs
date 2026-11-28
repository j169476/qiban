using System.Diagnostics;

namespace Qiban.DesktopProbe;

internal static class LocalQqComponents
{
    internal static int SelectFolder()
    {
        Application.EnableVisualStyles();
        using var dialog = new FolderBrowserDialog {
            Description = "选择本机 QQ 9.9.28-46928 的安装目录，或旧栖伴的 resources\\qq 目录",
            UseDescriptionForTitle = true, ShowNewFolderButton = false
        };
        if (dialog.ShowDialog() != DialogResult.OK) return 0;
        var worker = Path.Combine(AppContext.BaseDirectory, "resources", "storage", "Qiban.Storage.exe");
        try {
            var info = new ProcessStartInfo(worker) { UseShellExecute = false, CreateNoWindow = true };
            info.ArgumentList.Add("--import-qq-runtime");
            info.ArgumentList.Add(dialog.SelectedPath);
            using var child = Process.Start(info);
            if (child is null) throw new IOException();
            child.WaitForExit();
            if (child.ExitCode == 0) {
                MessageBox.Show("组件已校验。可以打开栖伴，在「平台与会话」登录 QQ。", "栖伴");
                return 0;
            }
        }
        catch (Exception e) when (e is IOException or System.ComponentModel.Win32Exception) { }
        MessageBox.Show("导入未完成。请核对版本和目录，也可以选择旧版栖伴中完整的 resources\\qq 文件夹。",
                        "栖伴", MessageBoxButtons.OK, MessageBoxIcon.Warning);
        return 1;
    }
}
