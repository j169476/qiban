// SPDX-License-Identifier: MIT
using System.Text.Json;
using System.Security.Cryptography;

namespace Qiban.DesktopProbe;

internal sealed partial class ProbeWindow
{
    async Task<JsonElement> FixturePageCall(string operation, object arguments)
    {
        var request=JsonSerializer.Serialize(new {action="management",operation,arguments,request_id=Guid.NewGuid().ToString("N")});
        await view.CoreWebView2.ExecuteScriptAsync("""
            (packet=>{window.fixtureReply=null;
              function reply({data}){if(data.type==='management'&&data.request_id===packet.request_id){
                window.fixtureReply=data.response;chrome.webview.removeEventListener('message',reply);}}
              chrome.webview.addEventListener('message',reply);chrome.webview.postMessage(packet);
            })(
            """+request+")");
        await Until(()=>JsBool("window.fixtureReply!==null"),30000);
        using var result=JsonDocument.Parse(await view.CoreWebView2.ExecuteScriptAsync("window.fixtureReply"));
        if(!result.RootElement.GetProperty("ok").GetBoolean())
            throw new IOException(operation+":"+result.RootElement.GetProperty("error").GetString());
        return result.RootElement.GetProperty("result").Clone();
    }

    async Task RemoteFixtureSmoke(string output)
    {
        var checks=new List<string>();
        string step="runtime.status";
        try
        {
            foreach(var (op,args) in new (string,object)[]{
                ("runtime.status",new{}),("context.workspace",new{}),("files.list",new{after="",limit=1}),
                ("reminders.list",new{after=""}),("backups.list",new{})})
            {
                step=op;await FixturePageCall(op,args); checks.Add(step);
            }
            step="facts.retention";
            var before=await FixturePageCall(step,new{});
            int original=before.GetProperty("days").GetInt32();
            int longer=original==3650?3649:original+1;
            step="facts.retention_save";
            var updated=await FixturePageCall(step,new {days=longer,expected=before.GetProperty("revision")});
            try
            {
                var current=await FixturePageCall("facts.retention",new{});
                if(current.GetProperty("days").GetInt32()!=longer)throw new IOException("fixture_write_missing");
                checks.Add("facts.retention_save+read");
            }
            finally
            {
                await FixturePageCall("facts.retention_save",new {days=original,expected=updated.GetProperty("revision")});
            }
            step="reconnect";
            DisconnectRemote();await ConnectRemote();await Until(()=>Task.FromResult(loaded && ReadyForManagement),30000);
            if((await FixturePageCall("facts.retention",new{})).GetProperty("days").GetInt32()!=original)
                throw new IOException("fixture_restore_missing");
            checks.Add("restore+reconnect+read");
            step="native-files";
            // Use the same native-only file exchange as the real picker. Keep one
            // disabled synthetic file in this explicitly selected loopback test instance.
            var bytes=new byte[2*256*1024+11];new Random(1825).NextBytes(bytes);
            string source=Path.Combine(Program.Paths.Temporary,"remote-fixture-source.bin"),
                saved=Path.Combine(Program.Paths.Temporary,"remote-fixture-download.bin");
            File.WriteAllBytes(source,bytes);
            try
            {
                receivingSession.Value=remote;
                async Task<JsonElement> Native(string op,object args)
                {
                    var reply=await CallInstance(null,JsonSerializer.SerializeToElement(new{
                        action="management",operation=op,arguments=args,request_id=Guid.NewGuid().ToString("N")}));
                    if(!reply.GetProperty("ok").GetBoolean())throw new IOException(reply.GetProperty("error").GetString());
                    return reply.GetProperty("result");
                }
                var uploaded=await Native("files.import_file",new {path=source,tags=Array.Empty<string>()});
                var item=uploaded.GetProperty("item");
                if(item.GetProperty("enabled").GetBoolean())throw new IOException("fixture_file_enabled");
                await Native("library.export",new {layer="files",identifier=item.GetProperty("id"),revision=item.GetProperty("revision"),path=saved});
                if(!CryptographicOperations.FixedTimeEquals(SHA256.HashData(bytes),SHA256.HashData(File.ReadAllBytes(saved))))
                    throw new IOException("fixture_download_changed");
                checks.Add("native-files.import+export+sha256");
            }
            finally{File.Delete(source);File.Delete(saved);}
            File.WriteAllText(output,JsonSerializer.Serialize(new{ok=true,checks}));
        }
        catch(Exception error)
        {
            File.WriteAllText(output,JsonSerializer.Serialize(new {ok=false,step,checks,error=error is IOException?error.Message:error.GetType().Name}));
            Result=1;
        }
    }
}
