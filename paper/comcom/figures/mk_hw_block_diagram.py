nodes=[("CMNODE01","16 GB","controller · web UI","agent (70 % cap)"),("CMNODE02","16 GB","agent",""),("CMNODE03","16 GB","agent",""),("CMNODE04","16 GB","agent",""),("CMNODE05","8 GB","agent",""),("CMNODE06","8 GB","agent","sink / BIRD ref.")]
o=[]
A=o.append
A('<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="620" viewBox="0 0 1200 620" font-family="Helvetica, Arial, sans-serif">')
A('<defs><marker id="ar" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="4" markerHeight="4" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="#c62828"/></marker></defs>')
A('<rect width="1200" height="620" fill="#fff"/>')
A('<rect x="20" y="20" width="790" height="580" rx="14" fill="#f4f7fb" stroke="#4a6fa5" stroke-width="2"/>')
A('<text x="40" y="50" font-size="20" font-weight="bold" fill="#1f3b63">DeskPi Super6C carrier board</text>')
A('<text x="40" y="72" font-size="13" fill="#444">per-module DC-DC · 100 W supply · M.2 NVMe and microSD per module</text>')
for i,(n,ram,r1,r2) in enumerate(nodes):
    x=40+i*127; y=92; c=x+58
    A(f'<rect x="{x}" y="{y}" width="116" height="160" rx="8" fill="#fff" stroke="#2e7d32" stroke-width="1.8"/>')
    for dy,t,fs,fw,col in [(22,n,14,"bold","#000"),(42,"Raspberry Pi CM5",12,"normal","#000"),(58,"BCM2712",11,"normal","#000"),(72,"4× Cortex-A76",11,"normal","#000"),(86,f"2.4 GHz · {ram}",11,"normal","#000"),(106,r1,10.5,"normal","#555"),(120,r2,10.5,"normal","#555")]:
        if t: A(f'<text x="{c}" y="{y+dy}" text-anchor="middle" font-size="{fs}" font-weight="{fw}" fill="{col}">{t}</text>')
    A(f'<rect x="{x+18}" y="{y+132}" width="80" height="20" rx="4" fill="#e8f5e9" stroke="#2e7d32"/>')
    A(f'<text x="{c}" y="{y+146}" text-anchor="middle" font-size="10.5">RP1 · 1 GbE</text>')
    A(f'<line x1="{c}" y1="{y+152}" x2="{c}" y2="330" stroke="#333" stroke-width="2.4"/>')
    A(f'<text x="{c+5}" y="{y+200}" font-size="10.5" fill="#333">1 Gb/s</text>')
A('''<rect x="40" y="330" width="750" height="84" rx="8" fill="#fff3e0" stroke="#e65100" stroke-width="2"/>
<text x="415" y="358" text-anchor="middle" font-size="16" font-weight="bold">Onboard RTL8370N 8-port gigabit switch (unmanaged: no VLANs, no port isolation)</text>
<text x="415" y="380" text-anchor="middle" font-size="12.5">6 ports → one per CM5 · 2 ports → external RJ45 jacks ETH0 and ETH1 · fabric measured 5.5 Gb/s aggregate</text>
<text x="415" y="399" text-anchor="middle" font-size="12" fill="#555">every CM5 link carries both subnets untagged: management 192.168.100.0/24 and test 10.100.0.0/24</text>
<line x1="205" y1="414" x2="205" y2="470" stroke="#1565c0" stroke-width="2.4"/>
<rect x="160" y="470" width="90" height="40" rx="6" fill="#e3f2fd" stroke="#1565c0" stroke-width="2"/>
<text x="205" y="496" text-anchor="middle" font-size="15" font-weight="bold" fill="#1565c0">ETH1</text>
<text x="40" y="545" font-size="12.5" fill="#1565c0">ETH1: web interface and control access</text>
<text x="40" y="562" font-size="12.5" fill="#1565c0">(laptop or lab router; HTTPS published by the lab router)</text>
<line x1="660" y1="414" x2="660" y2="470" stroke="#c62828" stroke-width="4"/>
<rect x="615" y="470" width="90" height="40" rx="6" fill="#ffebee" stroke="#c62828" stroke-width="2.2"/>
<text x="660" y="496" text-anchor="middle" font-size="15" font-weight="bold" fill="#c62828">ETH0</text>
<line x1="712" y1="490" x2="893" y2="490" stroke="#c62828" stroke-width="5" marker-end="url(#ar)" marker-start="url(#ar)"/>
<rect x="728" y="442" width="155" height="38" fill="#fff"/>
<rect x="728" y="506" width="155" height="50" fill="#fff"/>
<text x="805" y="458" text-anchor="middle" font-size="13.5" font-weight="bold" fill="#c62828">ONE 1 Gb/s link</text>
<text x="805" y="474" text-anchor="middle" font-size="12" fill="#c62828">(full duplex)</text>
<text x="805" y="520" text-anchor="middle" font-size="11.5" fill="#c62828">all BGP sessions and all</text>
<text x="805" y="535" text-anchor="middle" font-size="11.5" fill="#c62828">data-plane traffic of the</text>
<text x="805" y="550" text-anchor="middle" font-size="11.5" fill="#c62828">six nodes, both directions</text>
<rect x="905" y="330" width="275" height="270" rx="12" fill="#fafafa" stroke="#555" stroke-width="1.8" stroke-dasharray="6 4"/>
<text x="1042" y="356" text-anchor="middle" font-size="16" font-weight="bold">Device under test</text>
<text x="1042" y="374" text-anchor="middle" font-size="11.5" fill="#555">one at a time</text>''')
for j,(t,s) in enumerate([("Cisco ASR-920","IOS-XE 17.15 · hardware forwarding"),("Cisco 1841","IOS 15.1 · CEF · 100 Mb/s port"),("MikroTik CRS106","RouterOS 7.11 · 1 core · software fwd")]):
    y=388+j*58
    A(f'<rect x="922" y="{y}" width="240" height="48" rx="6" fill="#fff" stroke="#333"/>')
    A(f'<text x="1042" y="{y+20}" text-anchor="middle" font-size="13" font-weight="bold">{t}</text>')
    A(f'<text x="1042" y="{y+38}" text-anchor="middle" font-size="11">{s}</text>')
A('<text x="1042" y="582" text-anchor="middle" font-size="11" fill="#555">software reference: BIRD 2 on CMNODE06</text>')
kc=["• one 1 GbE NIC per module","• management and test share it","• unmanaged switch floods","   broadcast and unknown unicast",("• the DUT is reached through","#c62828"),("   ONE 1 Gb/s port (ETH0)","#c62828"),"• routed test traffic crosses","   ETH0 twice (to and from DUT)","• software timestamps, clocks","   synced by chrony (< 1 ms)"]
A('<text x="850" y="60" font-size="14" font-weight="bold">Key constraints</text>')
for k,t in enumerate(kc):
    col="#000"
    if isinstance(t,tuple): t,col=t
    A(f'<text x="850" y="{84+k*21}" font-size="12" fill="{col}">{t.replace("<","&lt;")}</text>')
A('</svg>')
open('/tmp/work/fig/hw.svg','w').write("\n".join(o))
