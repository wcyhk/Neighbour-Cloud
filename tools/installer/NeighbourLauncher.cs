using System;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;

namespace NeighbourLauncher
{
    internal static class Program
    {
        private const string Host = "127.0.0.1";
        private const int Port = 8080;

        [STAThread]
        private static int Main(string[] args)
        {
            bool ledMode = false;
            bool offlineOnly = false;
            bool stopMode = false;
            bool silentMode = false;
            bool checkUpdateMode = false;
            bool skipUpdate = false;

            foreach (string raw in args)
            {
                string arg = (raw ?? string.Empty).Trim().ToLowerInvariant();
                if (arg == "--led") ledMode = true;
                else if (arg == "--offline-only") offlineOnly = true;
                else if (arg == "--stop") stopMode = true;
                else if (arg == "--silent") silentMode = true;
                else if (arg == "--check-update") checkUpdateMode = true;
                else if (arg == "--skip-update") skipUpdate = true;
            }

            string appDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
            string localRoot = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "NeighbourPlatform"
            );
            string dataDir = Path.Combine(localRoot, "data");
            string logDir = Path.Combine(localRoot, "logs");
            string pidFile = Path.Combine(dataDir, "server.pid");

            if (stopMode)
            {
                return StopServer(appDir, pidFile, silentMode);
            }

            if (checkUpdateMode)
            {
                return RunCheckUpdate(appDir, dataDir, pidFile, ledMode, offlineOnly);
            }

            if (!skipUpdate && TryApplyStagedUpdate(appDir, dataDir, pidFile, ledMode, offlineOnly))
            {
                return 0;
            }

            string targetUrl = "http://" + Host + ":" + Port + (ledMode ? "/?led=1" : "/");
            string healthUrl = "http://" + Host + ":" + Port + "/health";

            if (IsHealthy(healthUrl, 800))
            {
                OpenBrowser(targetUrl);
                return 0;
            }

            Directory.CreateDirectory(dataDir);
            Directory.CreateDirectory(logDir);

            string pythonExe = Path.Combine(appDir, "runtime", "python.exe");
            if (!File.Exists(pythonExe))
            {
                MessageBox.Show(
                    "找不到內建 Python 執行環境：\n" + pythonExe + "\n\n請重新執行鄰伴安裝程式修復安裝。",
                    "鄰伴智慧社區平台",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return 1;
            }

            string logFile = Path.Combine(logDir, "server.log");
            TrimLogIfLarge(logFile, 2 * 1024 * 1024);

            string arguments = "-m deploy.cloud.offline_app --host " + Host + " --port " + Port +
                               " --storage-root \"" + dataDir + "\"";
            if (offlineOnly)
            {
                arguments += " --offline-only";
            }

            Process serverProcess = null;
            try
            {
                var startInfo = new ProcessStartInfo
                {
                    FileName = pythonExe,
                    Arguments = arguments,
                    WorkingDirectory = appDir,
                    UseShellExecute = false,
                    CreateNoWindow = true,
                    RedirectStandardOutput = true,
                    RedirectStandardError = true,
                    WindowStyle = ProcessWindowStyle.Hidden
                };
                startInfo.EnvironmentVariables["PYTHONUTF8"] = "1";
                startInfo.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";
                startInfo.EnvironmentVariables["NEIGHBOUR_OFFLINE_STORAGE_ROOT"] = dataDir;
                if (offlineOnly)
                {
                    startInfo.EnvironmentVariables["NEIGHBOUR_CLOUD_ORIGIN"] = "";
                }

                serverProcess = Process.Start(startInfo);
                if (serverProcess == null)
                {
                    throw new InvalidOperationException("無法啟動本機平台服務程序。");
                }

                object logLock = new object();
                DataReceivedEventHandler logWriter = (sender, e) =>
                {
                    if (string.IsNullOrEmpty(e.Data)) return;
                    try
                    {
                        lock (logLock)
                        {
                            File.AppendAllText(logFile, e.Data + Environment.NewLine);
                        }
                    }
                    catch
                    {
                        // Ignore logging IO errors.
                    }
                };
                serverProcess.OutputDataReceived += logWriter;
                serverProcess.ErrorDataReceived += logWriter;
                serverProcess.BeginOutputReadLine();
                serverProcess.BeginErrorReadLine();

                bool ready = false;
                for (int i = 0; i < 100; i++)
                {
                    if (serverProcess.HasExited)
                    {
                        break;
                    }
                    if (IsHealthy(healthUrl, 600))
                    {
                        ready = true;
                        break;
                    }
                    Thread.Sleep(250);
                }

                if (!ready)
                {
                    string hint = serverProcess.HasExited
                        ? "本機服務啟動後提早結束（結束代碼 " + serverProcess.ExitCode + "）。"
                        : "本機服務等待就緒逾時。";
                    MessageBox.Show(
                        hint + "\n\n請檢查日誌檔：\n" + logFile,
                        "鄰伴智慧社區平台",
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Error
                    );
                    return 1;
                }

                OpenBrowser(targetUrl);
                return 0;
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    "啟動鄰伴平台時發生錯誤：\n" + ex.Message + "\n\n日誌位置：" + logFile,
                    "鄰伴智慧社區平台",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return 1;
            }
        }

        private static int RunCheckUpdate(string appDir, string dataDir, string pidFile, bool ledMode, bool offlineOnly)
        {
            string pythonExe = Path.Combine(appDir, "runtime", "python.exe");
            if (!File.Exists(pythonExe))
            {
                MessageBox.Show("找不到內建執行環境，無法檢查更新。", "鄰伴智慧社區平台", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            }

            Directory.CreateDirectory(dataDir);
            string output = string.Empty;
            try
            {
                var psi = new ProcessStartInfo
                {
                    FileName = pythonExe,
                    Arguments = "-m deploy.cloud.auto_updater --app-dir \"" + appDir + "\" --data-dir \"" + dataDir + "\"",
                    WorkingDirectory = appDir,
                    UseShellExecute = false,
                    CreateNoWindow = true,
                    RedirectStandardOutput = true,
                    RedirectStandardError = true,
                    StandardOutputEncoding = Encoding.UTF8,
                    WindowStyle = ProcessWindowStyle.Hidden
                };
                psi.EnvironmentVariables["PYTHONUTF8"] = "1";
                psi.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";
                using (Process proc = Process.Start(psi))
                {
                    if (proc != null)
                    {
                        output = proc.StandardOutput.ReadToEnd();
                        proc.WaitForExit(180000);
                    }
                }
            }
            catch (Exception ex)
            {
                MessageBox.Show("檢查更新失敗：\n" + ex.Message, "鄰伴智慧社區平台", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return 1;
            }

            string status = ExtractJsonField(output, "status");
            string version = ExtractJsonField(output, "version");
            string current = ExtractJsonField(output, "current_version");

            if (status == "staged" || status == "already_staged")
            {
                if (TryApplyStagedUpdate(appDir, dataDir, pidFile, ledMode, offlineOnly))
                {
                    return 0;
                }
                MessageBox.Show("已下載新版（v" + version + "），但自動安裝失敗；請稍後再試。", "鄰伴智慧社區平台", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return 1;
            }

            if (status == "up_to_date")
            {
                MessageBox.Show("目前已是最新版本（v" + current + "）。", "鄰伴智慧社區平台", MessageBoxButtons.OK, MessageBoxIcon.Information);
                return 0;
            }

            if (status == "hash_mismatch")
            {
                MessageBox.Show("新版安裝檔 SHA-256 校驗失敗，已取消套用。", "鄰伴智慧社區平台", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return 1;
            }

            MessageBox.Show("暫時未能連線至 GitHub 檢查更新，請稍後再試。", "鄰伴智慧社區平台", MessageBoxButtons.OK, MessageBoxIcon.Information);
            return 0;
        }

        private static bool TryApplyStagedUpdate(string appDir, string dataDir, string pidFile, bool ledMode, bool offlineOnly)
        {
            string updatesDir = Path.Combine(dataDir, "updates");
            string stagedFile = Path.Combine(updatesDir, "staged-update.json");
            if (!File.Exists(stagedFile))
            {
                return false;
            }

            string json;
            try
            {
                json = File.ReadAllText(stagedFile, Encoding.UTF8);
            }
            catch
            {
                return false;
            }

            string stagedVersion = ExtractJsonField(json, "version");
            string installerPath = ExtractJsonField(json, "installer_path");
            string expectedSha = ExtractJsonField(json, "sha256").ToLowerInvariant();
            string installedVersion = ReadInstalledVersion(appDir);

            if (string.IsNullOrEmpty(stagedVersion) || CompareVersions(stagedVersion, installedVersion) <= 0)
            {
                SafeDeleteFile(stagedFile);
                return false;
            }

            if (string.IsNullOrEmpty(installerPath) || !File.Exists(installerPath) || expectedSha.Length != 64)
            {
                SafeDeleteFile(stagedFile);
                return false;
            }

            try
            {
                string actualSha = ComputeFileSha256(installerPath);
                if (!string.Equals(actualSha, expectedSha, StringComparison.OrdinalIgnoreCase))
                {
                    SafeDeleteFile(stagedFile);
                    SafeDeleteFile(installerPath);
                    return false;
                }
            }
            catch
            {
                return false;
            }

            // Stop all running service processes from this appDir before overwriting files.
            StopServer(appDir, pidFile, true);
            Thread.Sleep(500);
            SafeDeleteFile(stagedFile);

            try
            {
                var instPsi = new ProcessStartInfo
                {
                    FileName = installerPath,
                    Arguments = "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART",
                    UseShellExecute = false,
                    CreateNoWindow = true,
                    WindowStyle = ProcessWindowStyle.Hidden
                };
                using (Process inst = Process.Start(instPsi))
                {
                    if (inst == null)
                    {
                        return false;
                    }
                    inst.WaitForExit();
                    if (inst.ExitCode != 0)
                    {
                        return false;
                    }
                }
            }
            catch
            {
                return false;
            }

            SafeDeleteFile(installerPath);

            string newLauncher = Path.Combine(appDir, "NeighbourLauncher.exe");
            if (File.Exists(newLauncher))
            {
                string relaunchArgs = "--skip-update";
                if (ledMode) relaunchArgs += " --led";
                if (offlineOnly) relaunchArgs += " --offline-only";
                Process.Start(new ProcessStartInfo
                {
                    FileName = newLauncher,
                    Arguments = relaunchArgs,
                    WorkingDirectory = appDir,
                    UseShellExecute = true
                });
            }
            return true;
        }

        private static string ReadInstalledVersion(string appDir)
        {
            try
            {
                string path = Path.Combine(appDir, "VERSION.txt");
                return File.Exists(path) ? File.ReadAllText(path, Encoding.UTF8).Trim() : "0.0.0";
            }
            catch
            {
                return "0.0.0";
            }
        }

        private static int CompareVersions(string left, string right)
        {
            int[] a = ParseVersionParts(left);
            int[] b = ParseVersionParts(right);
            for (int i = 0; i < 3; i++)
            {
                if (a[i] != b[i]) return a[i].CompareTo(b[i]);
            }
            return 0;
        }

        private static int[] ParseVersionParts(string version)
        {
            var m = Regex.Match(version ?? string.Empty, @"(\d+)\.(\d+)\.(\d+)");
            if (!m.Success) return new[] { 0, 0, 0 };
            return new[]
            {
                int.Parse(m.Groups[1].Value),
                int.Parse(m.Groups[2].Value),
                int.Parse(m.Groups[3].Value)
            };
        }

        private static string ComputeFileSha256(string path)
        {
            using (var sha = SHA256.Create())
            using (var stream = File.OpenRead(path))
            {
                byte[] hash = sha.ComputeHash(stream);
                var sb = new StringBuilder(hash.Length * 2);
                foreach (byte b in hash)
                {
                    sb.Append(b.ToString("x2"));
                }
                return sb.ToString();
            }
        }

        private static string ExtractJsonField(string json, string field)
        {
            if (string.IsNullOrEmpty(json)) return string.Empty;
            var match = Regex.Match(json, "\"" + Regex.Escape(field) + "\"\\s*:\\s*\"((?:\\\\.|[^\"\\\\])*)\"");
            if (!match.Success) return string.Empty;
            return UnescapeJsonString(match.Groups[1].Value);
        }

        private static string UnescapeJsonString(string raw)
        {
            var sb = new StringBuilder(raw.Length);
            for (int i = 0; i < raw.Length; i++)
            {
                char ch = raw[i];
                if (ch == '\\' && i + 1 < raw.Length)
                {
                    char next = raw[++i];
                    if (next == '\\') sb.Append('\\');
                    else if (next == '"') sb.Append('"');
                    else if (next == '/') sb.Append('/');
                    else if (next == 'n') sb.Append('\n');
                    else if (next == 'r') sb.Append('\r');
                    else if (next == 't') sb.Append('\t');
                    else sb.Append(next);
                }
                else
                {
                    sb.Append(ch);
                }
            }
            return sb.ToString();
        }

        private static void SafeDeleteFile(string path)
        {
            try
            {
                if (File.Exists(path)) File.Delete(path);
            }
            catch
            {
                // Ignore cleanup failure.
            }
        }

        private static int StopServer(string appDir, string pidFile, bool silentMode)
        {
            bool stopped = false;
            try
            {
                if (File.Exists(pidFile))
                {
                    string raw = File.ReadAllText(pidFile).Trim();
                    int pid;
                    if (int.TryParse(raw, out pid) && pid > 0)
                    {
                        try
                        {
                            Process proc = Process.GetProcessById(pid);
                            if (proc.ProcessName.ToLowerInvariant().Contains("python"))
                            {
                                proc.Kill();
                                proc.WaitForExit(3000);
                                stopped = true;
                            }
                        }
                        catch
                        {
                            // Process already exited.
                        }
                    }
                    SafeDeleteFile(pidFile);
                }

                string runtimePrefix = Path.Combine(appDir, "runtime") + Path.DirectorySeparatorChar;
                foreach (Process proc in Process.GetProcessesByName("python"))
                {
                    try
                    {
                        string exePath = proc.MainModule != null ? proc.MainModule.FileName : string.Empty;
                        if (exePath.StartsWith(runtimePrefix, StringComparison.OrdinalIgnoreCase))
                        {
                            proc.Kill();
                            proc.WaitForExit(3000);
                            stopped = true;
                        }
                    }
                    catch
                    {
                        // Ignore inaccessible process.
                    }
                }
            }
            catch
            {
                // Ignore cleanup failure.
            }

            if (!silentMode)
            {
                MessageBox.Show(
                    stopped ? "已停止鄰伴本機服務。" : "目前沒有運行中的鄰伴本機服務。",
                    "鄰伴智慧社區平台",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information
                );
            }
            return 0;
        }

        private static bool IsHealthy(string url, int timeoutMs)
        {
            try
            {
                var req = (HttpWebRequest)WebRequest.Create(url);
                req.Method = "GET";
                req.Timeout = timeoutMs;
                req.ReadWriteTimeout = timeoutMs;
                req.Proxy = null;
                using (var resp = (HttpWebResponse)req.GetResponse())
                {
                    return resp.StatusCode == HttpStatusCode.OK;
                }
            }
            catch
            {
                return false;
            }
        }

        private static void OpenBrowser(string url)
        {
            Process.Start(new ProcessStartInfo
            {
                FileName = url,
                UseShellExecute = true
            });
        }

        private static void TrimLogIfLarge(string logFile, long maxBytes)
        {
            try
            {
                if (File.Exists(logFile) && new FileInfo(logFile).Length > maxBytes)
                {
                    File.WriteAllText(logFile, string.Empty);
                }
            }
            catch
            {
                // Ignore trim failure.
            }
        }
    }
}
