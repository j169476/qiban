// SPDX-License-Identifier: MIT
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace Qiban.DesktopProbe;

// Only the native pickers supply paths. The remote endpoint receives file contents
// and session-bound handles. A WebView message cannot name a file to be opened.
internal sealed class RemoteDesktopFiles(Func<JsonElement,Task<JsonElement>> send)
{
    const int Block = 256 * 1024;
    const long MaxBackup = 512L * 1024 * 1024;
    readonly List<string> handles = new();
    sealed class Rejected(JsonElement response) : Exception { internal JsonElement Response => response; }

    async Task<JsonElement> Transfer(string operation, object arguments)
    {
        var reply = await send(JsonSerializer.SerializeToElement(new { action = "remote-files", operation, arguments }));
        if (!reply.GetProperty("ok").GetBoolean()) throw new Rejected(reply);
        return reply.GetProperty("result");
    }

    static string Handle(string? value)
    {
        if (value?.StartsWith("qiban-file:",StringComparison.Ordinal) == true) value=value[11..];
        if (value is null || !Guid.TryParseExact(value,"N",out _)) throw new InvalidDataException("remote_file_handle");
        return value;
    }

    async Task<string> Upload(string path, string purpose)
    {
        using var input = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read);
        long length = input.Length;
        if(length > (purpose == "portable.preview" ? MaxBackup : 10*1024*1024) || length == 0)
            throw new InvalidDataException("remote_file_size");
        var start=await Transfer("begin",new { purpose, name=Path.GetFileName(path), size=length });
        string handle=Handle(start.GetProperty("handle").GetString()); handles.Add(handle);
        using var hash=IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        byte[] buffer=new byte[Block]; long offset=0;
        while(offset < length)
        {
            int count=await input.ReadAsync(buffer.AsMemory(0,(int)Math.Min(buffer.Length,length-offset)));
            if(count==0)throw new EndOfStreamException();
            var part=await Transfer("write",new { handle, offset, data=Convert.ToBase64String(buffer,0,count) });
            hash.AppendData(buffer,0,count); offset+=count;
            if(part.GetProperty("offset").GetInt64()!=offset)throw new InvalidDataException("remote_file_offset");
        }
        var finish=await Transfer("finish",new { handle, sha256=Convert.ToHexString(hash.GetHashAndReset()).ToLowerInvariant() });
        var token=finish.GetProperty("path").GetString();
        if(token!="qiban-file:"+handle) throw new InvalidDataException("remote_file_handle");
        return token;
    }

    async Task Download(string token, string local, long limit, string? sha256, long? expected)
    {
        string handle=Handle(token); handles.Add(handle);
        using var output = new FileStream(local,FileMode.CreateNew,FileAccess.Write,FileShare.None);
        using var digest = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        long offset=0;
        while (true)
        {
            var result=await Transfer("read",new { handle,offset });
            var block=result.GetProperty("data").GetBytesFromBase64();
            bool eof=result.GetProperty("eof").GetBoolean(); offset+=block.Length;
            if (block.Length>Block || block.Length==0&&!eof || offset>limit || result.GetProperty("offset").GetInt64()!=offset)
                throw new InvalidDataException("remote_file_offset");
            await output.WriteAsync(block); digest.AppendData(block);
            if(eof) break;
        }
        if ((expected.HasValue && expected.Value!=offset) ||
            (sha256 is not null && !Convert.ToHexString(digest.GetHashAndReset()).Equals(sha256,StringComparison.OrdinalIgnoreCase)))
            throw new InvalidDataException("remote_file_checksum");
    }

    internal async Task<JsonElement> Call(JsonElement request)
    {
        string action=request.GetProperty("action").GetString()!, op=request.GetProperty("operation").GetString()!;
        bool portable=action==DesktopPortable.Action;
        bool upload=action=="management" && op is "room.post_files" or "files.import_file" or "stickers.import_file" or "library.replace";
        bool download=action=="management" && op=="library.export";
        if(!upload && !download && !(portable && op is "export" or "preview"))return await send(request);
        var envelope=JsonNode.Parse(request.GetRawText())!.AsObject();
        var args=envelope["arguments"]!.AsObject();
        string? destination=null, keyDestination=null;
        var temporary=new List<string>();
        string Stage(string path) {
            string target=Path.Combine(Path.GetDirectoryName(path)!,Guid.NewGuid().ToString("N")+".qiban.tmp");
            temporary.Add(target);return target;
        }
        try
        {
            if (op=="room.post_files")
                foreach (var file in args["files"]!.AsArray())
                    file!["path"]=await Upload(file["path"]!.GetValue<string>(),op);
            else if(upload) args["path"]=await Upload(args["path"]!.GetValue<string>(),op);
            else if(portable && op=="preview")
            {
                args["backup"]=await Upload(args["backup"]!.GetValue<string>(),"portable.preview");
                args["key_file"]=await Upload(args["key_file"]!.GetValue<string>(),"portable.preview");
            }
            else
            {
                destination=args["path"]!.GetValue<string>();args["path"]=Path.GetFileName(destination);
                if(portable)
                {
                    keyDestination=Path.ChangeExtension(destination,".cckey");
                    if(File.Exists(destination)||File.Exists(keyDestination)||destination.Equals(keyDestination,StringComparison.OrdinalIgnoreCase))
                        return JsonSerializer.SerializeToElement(new { ok=false,error="file_exists",message="请选择未使用的备份文件名，备份与密钥会同时保存在该目录。" });
                }
            }
            var response=await send(JsonSerializer.SerializeToElement(envelope));
            if(destination is null || !response.GetProperty("ok").GetBoolean())return response;
            var result=response.GetProperty("result");string staged=Stage(destination);
            await Download(result.GetProperty("download").GetString()!,staged,portable?MaxBackup:10*1024*1024,
                portable?result.GetProperty("backup_sha256").GetString():null,portable?result.GetProperty("backup_bytes").GetInt64():null);
            if(portable)
            {
                string stagedKey=Stage(keyDestination!);
                await Download(result.GetProperty("key_download").GetString()!,stagedKey,300,result.GetProperty("key_sha256").GetString(),result.GetProperty("key_bytes").GetInt64());
                File.Move(stagedKey,keyDestination!);
                try{File.Move(staged,destination);}catch{File.Delete(keyDestination!);throw;}
                return response;
            }
            File.Move(staged,destination,true);
            return JsonSerializer.SerializeToElement(new { ok=true,result=new { saved=true } });
        }
        catch(Rejected error){return error.Response;}
        catch(Exception error) when(error is InvalidDataException or UnauthorizedAccessException or FormatException)
        {return JsonSerializer.SerializeToElement(new {ok=false,error="file_transfer",message="文件传输未完成，请核对原件与保存位置。"});}
        finally
        {
            foreach(var temp in temporary)try{File.Delete(temp);}catch(IOException){}
            foreach(var handle in handles)try{await Transfer("discard",new {handle});}catch(Exception error) when(error is IOException or Rejected or OperationCanceledException){}
        }
    }
}
