using System;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using Microsoft.Win32.SafeHandles;

internal static class SugarAgentEgressHelper
{
    const int Protocol = 1;
    const uint EXTENDED_STARTUPINFO_PRESENT = 0x00080000;
    const uint INFINITE = 0xffffffff;
    const uint SE_GROUP_ENABLED = 0x00000004;
    const int ERROR_ALREADY_EXISTS = 183;
    const int ERROR_FILE_NOT_FOUND = 2;
    const int PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009;
    const string DefaultProfileName = "SugarAgent.Scoped.Default";
    const string CapInternetClient = "S-1-15-3-1";
    const string CapPrivateNetworkClientServer = "S-1-15-3-3";

    [StructLayout(LayoutKind.Sequential)] struct SID_AND_ATTRIBUTES { public IntPtr Sid; public uint Attributes; }
    [StructLayout(LayoutKind.Sequential)] struct SECURITY_CAPABILITIES { public IntPtr AppContainerSid; public IntPtr Capabilities; public uint CapabilityCount; public uint Reserved; }
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)] struct STARTUPINFO { public int cb; public string lpReserved; public string lpDesktop; public string lpTitle; public uint dwX; public uint dwY; public uint dwXSize; public uint dwYSize; public uint dwXCountChars; public uint dwYCountChars; public uint dwFillAttribute; public uint dwFlags; public short wShowWindow; public short cbReserved2; public IntPtr lpReserved2; public IntPtr hStdInput; public IntPtr hStdOutput; public IntPtr hStdError; }
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)] struct STARTUPINFOEX { public STARTUPINFO StartupInfo; public IntPtr lpAttributeList; }
    [StructLayout(LayoutKind.Sequential)] struct PROCESS_INFORMATION { public IntPtr hProcess; public IntPtr hThread; public uint dwProcessId; public uint dwThreadId; }

    [DllImport("userenv.dll", CharSet = CharSet.Unicode)] static extern int CreateAppContainerProfile(string name, string displayName, string description, IntPtr capabilities, uint count, out IntPtr sid);
    [DllImport("userenv.dll", CharSet = CharSet.Unicode)] static extern int DeriveAppContainerSidFromAppContainerName(string name, out IntPtr sid);
    [DllImport("userenv.dll", CharSet = CharSet.Unicode)] static extern int DeleteAppContainerProfile(string name);
    [DllImport("kernel32.dll", SetLastError = true)] static extern bool InitializeProcThreadAttributeList(IntPtr list, int count, int flags, ref IntPtr size);
    [DllImport("kernel32.dll", SetLastError = true)] static extern bool UpdateProcThreadAttribute(IntPtr list, uint flags, IntPtr attribute, IntPtr value, IntPtr size, IntPtr previous, IntPtr returned);
    [DllImport("kernel32.dll")] static extern void DeleteProcThreadAttributeList(IntPtr list);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)] static extern bool CreateProcessW(string application, StringBuilder commandLine, IntPtr processAttributes, IntPtr threadAttributes, bool inheritHandles, uint flags, IntPtr environment, string currentDirectory, ref STARTUPINFOEX startup, out PROCESS_INFORMATION info);
    [DllImport("kernel32.dll")] static extern uint WaitForSingleObject(IntPtr handle, uint milliseconds);
    [DllImport("kernel32.dll", SetLastError = true)] static extern bool GetExitCodeProcess(IntPtr process, out uint exitCode);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    [DllImport("kernelbase.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    static extern bool DeriveCapabilitySidsFromName(string name, out IntPtr groups, out uint groupCount, out IntPtr caps, out uint capCount);
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, EntryPoint = "ConvertStringSidToSidW", SetLastError = true)] static extern bool ConvertStringSidToSid(string stringSid, out IntPtr sid);
    [DllImport("kernel32.dll")] static extern IntPtr LocalFree(IntPtr memory);
    [DllImport("kernel32.dll", SetLastError = true)] static extern bool SetHandleInformation(IntPtr handle, uint mask, uint flags);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    static extern SafeFileHandle CreateFileW(string name, uint access, uint share, IntPtr attributes, uint creation, uint flags, IntPtr template);
    [DllImport("kernel32.dll")] static extern IntPtr GetStdHandle(int which);

    static readonly JavaScriptSerializer Json = new JavaScriptSerializer();

    static string Canonical(IDictionary<string, object> value)
    {
        var keys = new List<string>(value.Keys); keys.Sort(StringComparer.Ordinal);
        var parts = new List<string>();
        foreach (var key in keys) parts.Add(CanonicalString(key) + ":" + CanonicalValue(value[key]));
        return "{" + string.Join(",", parts.ToArray()) + "}";
    }

    static string CanonicalValue(object value)
    {
        if (value is string) return CanonicalString((string)value);
        if (value is bool) return ((bool)value) ? "true" : "false";
        var dict = value as IDictionary<string, object>;
        if (dict != null) return Canonical(dict);
        var array = value as System.Collections.IEnumerable;
        if (array != null && !(value is string)) { var items = new List<string>(); foreach (var item in array) items.Add(CanonicalValue(item)); return "[" + string.Join(",", items.ToArray()) + "]"; }
        return Json.Serialize(value);
    }

    static string CanonicalString(string value)
    {
        // Match Python json.dumps(ensure_ascii=False), including apostrophes
        // and HTML characters which JavaScriptSerializer unnecessarily escapes.
        var result = new StringBuilder("\"");
        foreach (char c in value) {
            switch (c) {
                case '"': result.Append("\\\""); break;
                case '\\': result.Append("\\\\"); break;
                case '\b': result.Append("\\b"); break;
                case '\f': result.Append("\\f"); break;
                case '\n': result.Append("\\n"); break;
                case '\r': result.Append("\\r"); break;
                case '\t': result.Append("\\t"); break;
                default:
                    if (c < 32) result.Append("\\u").Append(((int)c).ToString("x4"));
                    else result.Append(c);
                    break;
            }
        }
        return result.Append('"').ToString();
    }

    static byte[] Base64Url(string raw)
    {
        raw = raw.Replace('-', '+').Replace('_', '/');
        raw += new string('=', (4 - raw.Length % 4) % 4);
        return Convert.FromBase64String(raw);
    }

    static bool FixedEquals(string a, string b)
    {
        if (a == null || b == null || a.Length != b.Length) return false;
        int diff = 0; for (int i = 0; i < a.Length; i++) diff |= a[i] ^ b[i]; return diff == 0;
    }

    static IDictionary<string, object> VerifyTicket(string encoded)
    {
        var envelope = Json.Deserialize<Dictionary<string, object>>(Encoding.UTF8.GetString(Base64Url(encoded)));
        var payload = (IDictionary<string, object>)envelope["payload"];
        byte[] key = Base64Url(Environment.GetEnvironmentVariable("SUGAR_AGENT_EGRESS_SESSION_KEY") ?? "");
        string expected;
        using (var hmac = new HMACSHA256(key)) expected = BitConverter.ToString(hmac.ComputeHash(Encoding.UTF8.GetBytes(Canonical(payload)))).Replace("-", "").ToLowerInvariant();
        if (!FixedEquals(expected, Convert.ToString(envelope["signature"]))) throw new InvalidDataException("ticket signature mismatch");
        if (Convert.ToInt32(payload["version"]) != Protocol) throw new InvalidDataException("unsupported ticket protocol");
        long now = DateTimeOffset.UtcNow.ToUnixTimeSeconds();
        if (now < Convert.ToInt64(payload["issued_at"]) - 30 || now > Convert.ToInt64(payload["expires_at"])) throw new InvalidDataException("ticket expired or not active");
        if (!FixedEquals(Convert.ToString(payload["command_digest"]), Environment.GetEnvironmentVariable("SUGAR_AGENT_EGRESS_COMMAND_DIGEST"))) throw new InvalidDataException("command digest mismatch");
        ClaimNonce(Convert.ToString(payload["session_id"]), Convert.ToString(payload["nonce"]));
        return payload;
    }

    static void ClaimNonce(string session, string nonce)
    {
        string root = Path.Combine(Path.GetTempPath(), "sugaragent-egress-nonces", Sha256(session).Substring(0, 24)); Directory.CreateDirectory(root);
        string marker = Path.Combine(root, Sha256(nonce) + ".used");
        string nativePath = marker.StartsWith(@"\\?\", StringComparison.Ordinal) ? marker :
            marker.StartsWith(@"\\", StringComparison.Ordinal) ? @"\\?\UNC\" + marker.Substring(2) : @"\\?\" + marker;
        using (var handle = CreateFileW(nativePath, 0x40000000, 0, IntPtr.Zero, 1, 0x80, IntPtr.Zero)) {
            if (handle.IsInvalid) {
                int error = Marshal.GetLastWin32Error();
                if (error == 80 || error == ERROR_ALREADY_EXISTS) throw new InvalidDataException("ticket nonce was already used");
                throw new System.ComponentModel.Win32Exception(error, "cannot claim ticket nonce (" + error + ")");
            }
        }
    }

    static string Sha256(string value) { using (var hash = SHA256.Create()) return BitConverter.ToString(hash.ComputeHash(Encoding.UTF8.GetBytes(value ?? ""))).Replace("-", "").ToLowerInvariant(); }

    static string ProfileNameForKey(string profileKey, string sessionId)
    {
        string key = !string.IsNullOrWhiteSpace(profileKey) ? profileKey.Trim() : "";
        if (string.IsNullOrEmpty(key)) {
            if (string.IsNullOrWhiteSpace(sessionId)) return DefaultProfileName;
            key = "s:" + sessionId.Trim();
        }
        // Old profile SIDs may still have persistent directory grants.
        return "SugarAgent.Scoped." + Sha256(key).Substring(0, 16);
    }

    static IntPtr ProfileSid(string profileName)
    {
        IntPtr sid;
        int hr = CreateAppContainerProfile(profileName, "SugarAgent sandbox", "Session-isolated SugarAgent command sandbox", IntPtr.Zero, 0, out sid);
        if (hr != 0 && (hr & 0xffff) != ERROR_ALREADY_EXISTS) Marshal.ThrowExceptionForHR(hr);
        if (hr != 0) { hr = DeriveAppContainerSidFromAppContainerName(profileName, out sid); if (hr != 0) Marshal.ThrowExceptionForHR(hr); }
        return sid;
    }

    static void FreeSidArray(IntPtr array, uint count)
    {
        if (array == IntPtr.Zero) return;
        for (int i = 0; i < count; ++i) LocalFree(Marshal.ReadIntPtr(array, i * IntPtr.Size));
        LocalFree(array);
    }

    static SecurityIdentifier DirectoryCapability(string path, FileSystemRights rights, string scope)
    {
        string name = "SugarAgent.Directory." + Sha256(scope + "|" + (int)rights + "|" + path.ToUpperInvariant());
        IntPtr groups, caps;
        uint groupCount, capCount;
        if (!DeriveCapabilitySidsFromName(name, out groups, out groupCount, out caps, out capCount))
            throw new System.ComponentModel.Win32Exception();
        try {
            if (capCount != 1) throw new InvalidOperationException("Unexpected directory capability count");
            return new SecurityIdentifier(Marshal.ReadIntPtr(caps));
        } finally {
            FreeSidArray(groups, groupCount);
            FreeSidArray(caps, capCount);
        }
    }

    static int CleanupProfile(string profileKey, string sessionId)
    {
        string name = ProfileNameForKey(profileKey, sessionId);
        if (name == DefaultProfileName) return 64;
        int hr = DeleteAppContainerProfile(name);
        if (hr != 0 && (hr & 0xffff) != ERROR_FILE_NOT_FOUND) Marshal.ThrowExceptionForHR(hr);
        return 0;
    }

    static string Quote(string arg)
    {
        if (arg.Length > 0 && arg.IndexOfAny(new[] { ' ', '\t', '\n', '\v', '"' }) < 0) return arg;
        var b = new StringBuilder("\""); int slashes = 0;
        foreach (char c in arg) { if (c == '\\') { slashes++; continue; } if (c == '"') { b.Append('\\', slashes * 2 + 1).Append(c); slashes = 0; } else { b.Append('\\', slashes).Append(c); slashes = 0; } }
        b.Append('\\', slashes * 2).Append('"'); return b.ToString();
    }

    static int LaunchInAppContainer(string[] command, IDictionary<string, object> payload, bool allowNetwork)
    {
        command[0] = ResolveExecutable(command[0]);
        string sessionId = payload.ContainsKey("session_id") ? Convert.ToString(payload["session_id"]) : "";
        string profileKey = payload.ContainsKey("profile_key") ? Convert.ToString(payload["profile_key"]) : "";
        IntPtr sid = ProfileSid(ProfileNameForKey(profileKey, sessionId)), list = IntPtr.Zero, capabilitiesPtr = IntPtr.Zero, capArrayPtr = IntPtr.Zero;
        var capSids = new List<IntPtr>();
        var access = new FilesystemAccess();
        var info = new PROCESS_INFORMATION();
        try {
            string childDirectory = access.Prepare(payload);
            if (allowNetwork) {
                access.Capabilities.Add(CapInternetClient);
                access.Capabilities.Add(CapPrivateNetworkClientServer);
            }
            foreach (string capStr in access.Capabilities) {
                IntPtr capSid;
                if (!ConvertStringSidToSid(capStr, out capSid)) throw new System.ComponentModel.Win32Exception();
                capSids.Add(capSid);
            }
            if (capSids.Count != 0) {
                int entrySize = Marshal.SizeOf(typeof(SID_AND_ATTRIBUTES));
                capArrayPtr = Marshal.AllocHGlobal(entrySize * capSids.Count);
                for (int i = 0; i < capSids.Count; i++) {
                    var attr = new SID_AND_ATTRIBUTES { Sid = capSids[i], Attributes = SE_GROUP_ENABLED };
                    Marshal.StructureToPtr(attr, new IntPtr(capArrayPtr.ToInt64() + (long)i * entrySize), false);
                }
            }
            IntPtr size = IntPtr.Zero; InitializeProcThreadAttributeList(IntPtr.Zero, 1, 0, ref size);
            list = Marshal.AllocHGlobal(size); if (!InitializeProcThreadAttributeList(list, 1, 0, ref size)) throw new System.ComponentModel.Win32Exception();
            var capabilities = new SECURITY_CAPABILITIES { AppContainerSid = sid, Capabilities = capArrayPtr, CapabilityCount = (uint)capSids.Count, Reserved = 0 };
            capabilitiesPtr = Marshal.AllocHGlobal(Marshal.SizeOf(capabilities)); Marshal.StructureToPtr(capabilities, capabilitiesPtr, false);
            if (!UpdateProcThreadAttribute(list, 0, (IntPtr)PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, capabilitiesPtr, (IntPtr)Marshal.SizeOf(capabilities), IntPtr.Zero, IntPtr.Zero)) throw new System.ComponentModel.Win32Exception();
            var startup = new STARTUPINFOEX(); startup.StartupInfo.cb = Marshal.SizeOf(startup); startup.lpAttributeList = list;
            startup.StartupInfo.hStdInput = GetStdHandle(-10);
            startup.StartupInfo.hStdOutput = GetStdHandle(-11);
            startup.StartupInfo.hStdError = GetStdHandle(-12);
            startup.StartupInfo.dwFlags = 0x00000100;
            SetHandleInformation(startup.StartupInfo.hStdInput, 1, 1); SetHandleInformation(startup.StartupInfo.hStdOutput, 1, 1); SetHandleInformation(startup.StartupInfo.hStdError, 1, 1);
            var line = new StringBuilder(); foreach (string item in command) { if (line.Length > 0) line.Append(' '); line.Append(Quote(item)); }
            if (!CreateProcessW(null, line, IntPtr.Zero, IntPtr.Zero, true, EXTENDED_STARTUPINFO_PRESENT, IntPtr.Zero, childDirectory, ref startup, out info)) {
                int code = Marshal.GetLastWin32Error();
                throw new System.ComponentModel.Win32Exception(code, "CreateProcessW failed (" + code + ") for " + command[0] + " in " + childDirectory + "; verify AppContainer access to the executable, its dependencies and working directory");
            }
            WaitForSingleObject(info.hProcess, INFINITE); uint exit; if (!GetExitCodeProcess(info.hProcess, out exit)) throw new System.ComponentModel.Win32Exception(); return unchecked((int)exit);
        } finally {
            if (info.hThread != IntPtr.Zero) CloseHandle(info.hThread);
            if (info.hProcess != IntPtr.Zero) CloseHandle(info.hProcess);
            if (list != IntPtr.Zero) { DeleteProcThreadAttributeList(list); Marshal.FreeHGlobal(list); }
            if (capabilitiesPtr != IntPtr.Zero) Marshal.FreeHGlobal(capabilitiesPtr);
            if (capArrayPtr != IntPtr.Zero) Marshal.FreeHGlobal(capArrayPtr);
            foreach (IntPtr cs in capSids) if (cs != IntPtr.Zero) LocalFree(cs);
            if (sid != IntPtr.Zero) LocalFree(sid);
            access.Dispose();
        }
    }

    static bool HasDirectoryGrant(FileSystemSecurity acl, SecurityIdentifier sid,
                                  FileSystemRights rights, bool inherit)
    {
        uint self = 0, children = 0, required = (uint)rights;
        foreach (FileSystemAccessRule rule in acl.GetAccessRules(true, true, typeof(SecurityIdentifier))) {
            if ((!sid.Equals(rule.IdentityReference) && rule.IdentityReference.Value != "S-1-15-2-1") ||
                rule.AccessControlType != AccessControlType.Allow) continue;
            uint mask = unchecked((uint)(int)rule.FileSystemRights), expanded = mask & 0x0fffffff;
            if ((mask & 0x80000000) != 0) expanded |= 0x00120089; // FILE_GENERIC_READ
            if ((mask & 0x40000000) != 0) expanded |= 0x00120116; // FILE_GENERIC_WRITE
            if ((mask & 0x20000000) != 0) expanded |= 0x001200a0; // FILE_GENERIC_EXECUTE
            if ((mask & 0x10000000) != 0) expanded |= 0x001f01ff; // FILE_ALL_ACCESS
            if ((rule.PropagationFlags & PropagationFlags.InheritOnly) == 0) self |= expanded;
            if ((rule.PropagationFlags & PropagationFlags.NoPropagateInherit) == 0 &&
                (rule.InheritanceFlags & (InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit)) ==
                (InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit)) children |= expanded;
        }
        return (self & required) == required && (!inherit || (children & required) == required);
    }

    static string FullPath(string path)
    {
        if (string.IsNullOrWhiteSpace(path) || !Path.IsPathRooted(path))
            throw new InvalidDataException("Expected absolute filesystem path");
        string full = Path.GetFullPath(path);
        return full.Length == Path.GetPathRoot(full).Length ? full : full.TrimEnd(Path.DirectorySeparatorChar);
    }

    static bool Within(string path, string root)
    {
        return string.Equals(path, root, StringComparison.OrdinalIgnoreCase) ||
            path.StartsWith(root.TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase);
    }

    static List<string> Paths(IDictionary<string, object> fs, string key)
    {
        object raw;
        var result = new List<string>();
        if (!fs.TryGetValue(key, out raw) || !(raw is System.Collections.IEnumerable) || raw is string)
            throw new InvalidDataException("Invalid filesystem list: " + key);
        foreach (object entry in (System.Collections.IEnumerable)raw) {
            string path = FullPath(Convert.ToString(entry));
            if (!result.Exists(p => string.Equals(p, path, StringComparison.OrdinalIgnoreCase))) result.Add(path);
        }
        return result;
    }

    sealed class FilesystemAccess : IDisposable
    {
        public readonly HashSet<string> Capabilities = new HashSet<string>();
        readonly Stack<Action> rollback = new Stack<Action>();
        readonly string launchId = Guid.NewGuid().ToString("N");

        // Serialize only each read/modify/write, never the lifetime of a command.
        // Temporary ACEs have a unique principal so concurrent tickets cannot
        // revoke each other's access or inherit a crashed launch's permissions.
        static bool ChangeRule(string path, bool directory, FileSystemAccessRule rule, bool remove)
        {
            using (var mutex = new Mutex(false, "SugarAgent.Acl." + Sha256(path.ToUpperInvariant()))) {
                try { mutex.WaitOne(); } catch (AbandonedMutexException) { }
                try {
                    FileSystemSecurity acl = directory
                        ? (FileSystemSecurity)Directory.GetAccessControl(path, AccessControlSections.Access)
                        : File.GetAccessControl(path, AccessControlSections.Access);
                    if (remove) {
                        acl.RemoveAccessRuleSpecific(rule);
                    } else {
                        if (HasDirectoryGrant(acl, (SecurityIdentifier)rule.IdentityReference, rule.FileSystemRights,
                            rule.InheritanceFlags != InheritanceFlags.None))
                            return false;
                        acl.AddAccessRule(rule);
                    }
                    if (directory) Directory.SetAccessControl(path, (DirectorySecurity)acl);
                    else File.SetAccessControl(path, (FileSecurity)acl);
                    return true;
                } finally { mutex.ReleaseMutex(); }
            }
        }

        void GrantBranch(string path, SecurityIdentifier sid, FileSystemRights rights, List<string> denied, bool temporary)
        {
            if (denied.Exists(d => Within(path, d))) return;
            var attributes = File.GetAttributes(path);
            if ((attributes & FileAttributes.ReparsePoint) != 0) return;
            bool directory = (attributes & FileAttributes.Directory) != 0;
            bool split = directory && denied.Exists(d => Within(d, path));
            var rule = new FileSystemAccessRule(sid, rights,
                directory && !split ? InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit : InheritanceFlags.None,
                PropagationFlags.None, AccessControlType.Allow);
            if (ChangeRule(path, directory, rule, false) && temporary)
                rollback.Push(delegate { ChangeRule(path, directory, rule, true); });
            // Do not put an inheritable allow on an ancestor of protected data.
            // Only descend through the few branches that need exclusions.
            if (split) {
                foreach (string child in Directory.EnumerateFileSystemEntries(path))
                    GrantBranch(child, sid, rights, denied, temporary);
            }
        }

        public void Grant(string path, FileSystemRights rights, List<string> denied, bool temporary)
        {
            if (!Directory.Exists(path)) throw new DirectoryNotFoundException(path);
            if (denied.Exists(d => Within(path, d))) throw new UnauthorizedAccessException("Protected directory: " + path);
            var exclusions = denied.FindAll(d => Within(d, path)).ConvertAll(d => d.ToUpperInvariant());
            exclusions.Sort(StringComparer.Ordinal);
            // A grant made before a path became protected must not be reactivated.
            SecurityIdentifier sid = DirectoryCapability(path, rights, string.Join("|", exclusions.ToArray()));
            if (temporary) {
                // A pre-provisioned directory needs only its matching capability
                // in this token. All other external writes get a one-use SID.
                var acl = Directory.GetAccessControl(path, AccessControlSections.Access);
                if (HasDirectoryGrant(acl, sid, rights, exclusions.Count == 0)) temporary = false;
                else sid = DirectoryCapability(path, rights, launchId);
            }
            try {
                GrantBranch(path, sid, rights, denied, temporary);
                Capabilities.Add(sid.Value);
            } catch (Exception exc) {
                throw new IOException("Cannot prepare AppContainer directory access for '" + path + "': " + exc.Message, exc);
            }
        }

        public string Prepare(IDictionary<string, object> payload)
        {
            object raw;
            if (!payload.TryGetValue("filesystem", out raw) || !(raw is IDictionary<string, object>))
                throw new InvalidDataException("Missing filesystem grants");
            var fs = (IDictionary<string, object>)raw;
            var writes = Paths(fs, "write_dirs");
            var reads = Paths(fs, "read_dirs");
            var denied = Paths(fs, "deny_read_dirs");
            string workspace = Convert.ToString(fs["workspace"]);
            // Standalone probes without a requested workspace run in a system
            // directory. Never substitute another cwd for a real shell request.
            string cwd = workspace.Length == 0 ? Environment.SystemDirectory : FullPath(Environment.CurrentDirectory);
            if (denied.Exists(d => Within(cwd, d)) || (workspace.Length != 0 &&
                !writes.Exists(p => Within(cwd, p)) && !reads.Exists(p => Within(cwd, p))))
                throw new UnauthorizedAccessException("Working directory is outside the approved roots: " + cwd);

            Environment.SetEnvironmentVariable("SUGAR_AGENT_EGRESS_SCRATCH", null);
            foreach (string scratch in Paths(fs, "scratch_dirs")) {
                if (!writes.Exists(p => string.Equals(p, scratch, StringComparison.OrdinalIgnoreCase)))
                    throw new InvalidDataException("Scratch directory is not writable in this ticket");
                Environment.SetEnvironmentVariable("SUGAR_AGENT_EGRESS_SCRATCH", scratch);
            }
            foreach (string path in writes)
                Grant(path, FileSystemRights.Modify, denied, !string.Equals(path, workspace, StringComparison.OrdinalIgnoreCase));
            foreach (string path in reads)
                Grant(path, FileSystemRights.ReadAndExecute, denied, false);
            foreach (string path in Paths(fs, "runtime_read_dirs"))
                Grant(path, FileSystemRights.ReadAndExecute, denied, false);
            if (workspace.Length != 0) {
                var acl = Directory.GetAccessControl(cwd, AccessControlSections.Access);
                bool accessible = false;
                foreach (string sid in Capabilities) {
                    if (HasDirectoryGrant(acl, new SecurityIdentifier(sid), FileSystemRights.ReadAndExecute, false)) {
                        accessible = true;
                        break;
                    }
                }
                if (!accessible)
                    throw new UnauthorizedAccessException("Working directory is inaccessible to the sandbox: " + cwd);
            }
            return cwd;
        }

        public void Dispose()
        {
            Exception failure = null;
            while (rollback.Count > 0) {
                try { rollback.Pop()(); }
                catch (DirectoryNotFoundException) { }
                catch (FileNotFoundException) { }
                catch (Exception exc) { failure = exc; }
            }
            if (failure != null) throw new IOException("Failed to remove temporary sandbox ACL: " + failure.Message, failure);
        }
    }


    static string ResolveExecutable(string executable)
    {
        if (Path.IsPathRooted(executable) && File.Exists(executable)) return executable;
        string path = Environment.GetEnvironmentVariable("PATH") ?? "";
        string[] extensions = Path.HasExtension(executable) ? new[] { "" } : (Environment.GetEnvironmentVariable("PATHEXT") ?? ".COM;.EXE;.BAT;.CMD").Split(';');
        foreach (string directory in path.Split(Path.PathSeparator)) foreach (string extension in extensions) {
            string candidate = Path.Combine(directory.Trim('"'), executable + extension);
            if (File.Exists(candidate)) return candidate;
        }
        return executable;
    }

    static int Main(string[] args)
    {
        try {
            Console.OutputEncoding = Encoding.UTF8;
            if (args.Length == 2 && args[0] == "health" && args[1] == "--json") {
                DirectoryCapability(Environment.SystemDirectory, FileSystemRights.ReadAndExecute, "");
                Console.WriteLine(Json.Serialize(new {
                    protocol = Protocol,
                    enforcement = "partial",
                    backend = "windows-appcontainer",
                    capabilities = new[] { "deny-network", "process-tree", "ipv4", "ipv6", "dns", "filesystem-grants", "network-in-sandbox", "per-session-sid", "scoped-filesystem" },
                    reason = "Per-launch directory capabilities with session profiles. Approved network access is not destination-limited."
                }));
                return 0;
            }
            if (args.Length >= 3 && args[0] == "install-acl" && (args[1] == "--workspace" || args[1] == "--runtime")) {
                using (var access = new FilesystemAccess()) {
                    var denied = new List<string>();
                    for (int i = 3; i < args.Length; ++i) denied.Add(FullPath(args[i]));
                    access.Grant(FullPath(args[2]), args[1] == "--workspace" ? FileSystemRights.Modify : FileSystemRights.ReadAndExecute,
                        denied, false);
                }
                return 0;
            }
            if (args.Length == 3 && args[0] == "cleanup-profile" && args[1] == "--session") {
                return CleanupProfile("", args[2]);
            }
            if (args.Length == 3 && args[0] == "cleanup-profile" && args[1] == "--profile-key") {
                return CleanupProfile(args[2], "");
            }
            if (args.Length >= 5 && args[0] == "launch" && args[1] == "--ticket") {
                int marker = Array.IndexOf(args, "--", 3); if (marker < 0 || marker == args.Length - 1) throw new InvalidDataException("missing command");
                var payload = VerifyTicket(args[2]); Environment.SetEnvironmentVariable("SUGAR_AGENT_EGRESS_SESSION_KEY", null); Environment.SetEnvironmentVariable("SUGAR_AGENT_EGRESS_COMMAND_DIGEST", null);
                var command = new string[args.Length - marker - 1]; Array.Copy(args, marker + 1, command, 0, command.Length);
                bool allowNetwork = !string.Equals(Convert.ToString(payload["network"]), "deny", StringComparison.OrdinalIgnoreCase);
                return LaunchInAppContainer(command, payload, allowNetwork);
            }
            Console.Error.WriteLine("usage: sugaragent-egress-helper health --json | install-acl --workspace|--runtime PATH | cleanup-profile --session ID | launch --ticket TICKET -- command ..."); return 64;
        } catch (Exception exc) { Console.Error.WriteLine("egress helper: " + exc.Message); return 69; }
    }
}
