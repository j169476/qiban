// SPDX-License-Identifier: MIT
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace Qiban.DesktopProbe;

internal sealed class RemoteClientIdentity : IDisposable
{
    readonly FileStream endpoint, pins;
    internal readonly string Id, Host, DisplayName;

    internal RemoteClientIdentity(string profile)
    {
        static FileStream Open(string path)
        {
            if(Path.GetFullPath(path).StartsWith(@"\\",StringComparison.Ordinal))throw new InvalidDataException("remote_profile_invalid");
            return new FileStream(path,FileMode.Open,FileAccess.Read,FileShare.Read);
        }
        endpoint=Open(profile);
        try
        {
            if(endpoint.Length>65536)throw new InvalidDataException("remote_profile_invalid");
            using var doc=JsonDocument.Parse(endpoint);
            var data=doc.RootElement;
            Host=data.GetProperty("host").GetString()??throw new InvalidDataException("remote_host_invalid");
            var user=data.GetProperty("user").GetString();
            var port=data.GetProperty("port").GetInt32();
            if (string.IsNullOrWhiteSpace(user) || Host.Any(char.IsControl) || user.Any(char.IsControl) ||
                Host.Length>253 || user.Length>64 || port is <1 or >65535) throw new InvalidDataException("remote_profile_invalid");
            DisplayName=Host.Contains(':')?$"{user}@[{Host}]:{port}":$"{user}@{Host}:{port}";
            string Resolve(string name)=>Path.GetFullPath(data.GetProperty(name).GetString()??throw new InvalidDataException("remote_profile_invalid"),Path.GetDirectoryName(profile)!);
            var keyPath=Resolve("identity_file");var trustPath=Resolve("known_hosts");
            if(string.Equals(keyPath,trustPath,StringComparison.OrdinalIgnoreCase))throw new InvalidDataException("remote_profile_invalid");
            pins=Open(trustPath);
            try
            {
                if(pins.Length>4*1024*1024)throw new InvalidDataException("remote_profile_invalid");
                using var hash=IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
                // Pin the identity, settings and trusted hosts for the window lifetime. Both
                // source files stay read-locked; private key bytes are never inspected here.
                hash.AppendData(Encoding.UTF8.GetBytes(Path.GetDirectoryName(profile)!.ToUpperInvariant()));
                endpoint.Position=0; hash.AppendData(SHA256.HashData(endpoint));
                hash.AppendData(SHA256.HashData(pins));
                Id=Convert.ToHexString(hash.GetHashAndReset());
            }
            catch{pins.Dispose();throw;}
        }
        catch{endpoint.Dispose();throw;}
    }

    internal string DirectoryFor(string? root)=>Path.Combine(root??
        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"Qiban"),"RemoteClients",Id);
    public void Dispose(){pins.Dispose();endpoint.Dispose();}
}
