using System;
using System.Diagnostics;
using System.IO;
using System.Net;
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

            foreach (string raw in args)
            {
                string arg = (raw ?? string.Empty).Trim().ToLowerInvariant();
                if (arg == "--led") ledMode = true;
                else if (arg == "--offline-only") offlineOnly = true;
                else if (arg == "--stop") stopMode = true;
                else if (arg == "--silent") silentMode = true;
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
                return StopServer(pidFile, silentMode);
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

        private static int StopServer(string pidFile, bool silentMode)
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
                    try { File.Delete(pidFile); } catch { }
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
