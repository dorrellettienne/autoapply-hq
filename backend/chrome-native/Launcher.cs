using System;
using System.Diagnostics;
using System.IO;
using System.Threading.Tasks;
class Launcher {
    static int Main(string[] args) {
        if (args.Length < 1 || args[0] != "chrome-extension://oekfjnojjgecaaakfkflmmgfdpcgdhna/") return 2;
        string dir = AppDomain.CurrentDomain.BaseDirectory;
        string root = Path.GetFullPath(Path.Combine(dir, ".."));
        var si = new ProcessStartInfo(Path.Combine(root, ".venv", "Scripts", "python.exe"),
            "\""+Path.Combine(dir,"host.py")+"\" \""+args[0]+"\"");
        si.UseShellExecute=false; si.CreateNoWindow=true; si.WorkingDirectory=root;
        si.RedirectStandardInput=true; si.RedirectStandardOutput=true;
        using(var p=Process.Start(si)) {
            var input=Console.OpenStandardInput();
            var output=Console.OpenStandardOutput();
            var pipe=p.StandardInput.BaseStream;
            var header=new byte[4];
            int n=0;
            while(n<4) { int r=input.Read(header,n,4-n); if(r==0)return 3; n+=r; }
            uint size=BitConverter.ToUInt32(header,0);
            if(size==0||size>4096) return 4;
            var payload=new byte[size]; n=0;
            while(n<payload.Length){int r=input.Read(payload,n,payload.Length-n);if(r==0)return 3;n+=r;}
            pipe.Write(header,0,4);pipe.Write(payload,0,payload.Length);pipe.Flush();p.StandardInput.Close();
            p.StandardOutput.BaseStream.CopyTo(output);output.Flush();p.WaitForExit();return p.ExitCode;
        }
    }
}
