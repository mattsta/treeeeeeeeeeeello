import { useEffect, useState, type ReactNode } from "react";
import { Cat, Droplets, Moon, Sun, Wind, Zap, type LucideIcon } from "lucide-react";

const CAT_SPOTS = ["Server rack 2", "Dome 2, tomatoes", "Mina's chair", "Unknown (check boxes)"];
const POWER_BARS = [38, 52, 47, 66, 81, 74, 90, 84, 69, 77, 61, 72];

interface TileProps {
  icon: LucideIcon;
  label: string;
  value: string;
  note: string;
  accent: string;
  night: boolean;
  children: ReactNode;
}

function Tile({ icon: Icon, label, value, note, accent, night, children }: TileProps) {
  const surface = night ? "border-white/10 bg-white/5" : "border-slate-200 bg-white shadow-sm";
  return (
    <section className={`flex flex-col gap-3 rounded-2xl border p-4 transition-colors duration-500 ${surface}`}>
      <header className="flex items-center gap-2 text-sm font-medium">
        <Icon className={`h-4 w-4 ${accent}`} aria-hidden />
        <span className={night ? "text-slate-300" : "text-slate-600"}>{label}</span>
      </header>
      <p className="text-2xl font-semibold tracking-tight tabular-nums">{value}</p>
      <div className="flex h-12 items-end">{children}</div>
      <p className={`text-xs ${night ? "text-slate-400" : "text-slate-500"}`}>{note}</p>
    </section>
  );
}

export default function ColonyStatus() {
  const [night, setNight] = useState(true);
  const [tick, setTick] = useState(0);
  const [spot, setSpot] = useState(0);

  useEffect(() => {
    const timer = setInterval(() => setTick((t) => t + 1), 1500);
    return () => clearInterval(timer);
  }, []);

  const pressure = (101.2 + Math.sin(tick / 2) * 0.1).toFixed(1);
  const water = 72 + Math.round(Math.sin(tick / 3) * 2);
  const bars = POWER_BARS.map((_, i) => POWER_BARS[(i + tick) % POWER_BARS.length]);
  const page = night ? "bg-slate-950 text-slate-50" : "bg-slate-100 text-slate-900";
  const track = night ? "bg-white/10" : "bg-slate-200";

  return (
    <main className={`min-h-screen p-6 transition-colors duration-500 ${page}`}>
      <div className="mx-auto max-w-2xl">
        <header className="mb-5 flex items-center justify-between gap-4">
          <div>
            <h1 className="text-xl font-semibold tracking-tight">Tranquility Commons</h1>
            <p className={`text-sm ${night ? "text-slate-400" : "text-slate-500"}`}>
              41 people, 2 domes, all breathing
            </p>
          </div>
          <button
            type="button"
            onClick={() => setNight(!night)}
            className={`flex items-center gap-2 rounded-full px-4 py-2 text-sm font-medium transition hover:opacity-80 ${
              night ? "bg-white/10" : "bg-white shadow-sm"
            }`}
          >
            {night ? <Sun className="h-4 w-4" aria-hidden /> : <Moon className="h-4 w-4" aria-hidden />}
            {night ? "Day shift" : "Night shift"}
          </button>
        </header>

        <div className="grid grid-cols-2 gap-4">
          <Tile icon={Wind} label="Air" value={`${pressure} kPa`} note="Airlock B still hisses a little" accent="text-teal-500" night={night}>
            <span className="relative mb-2 ml-2 flex h-8 w-8">
              <span className="absolute inset-0 animate-ping rounded-full bg-teal-400 opacity-30" />
              <span className="relative m-auto h-4 w-4 rounded-full bg-teal-400" />
            </span>
          </Tile>

          <Tile icon={Droplets} label="Water" value={`${water}%`} note="Tank 3 is resting, and green" accent="text-sky-500" night={night}>
            <div className={`mb-4 h-3 w-full overflow-hidden rounded-full ${track}`}>
              <div className="h-full rounded-full bg-sky-500 transition-all duration-1000" style={{ width: `${water}%` }} />
            </div>
          </Tile>

          <Tile icon={Zap} label="Power" value={`${bars[bars.length - 1]} kW`} note="Charging batteries for the storm" accent="text-amber-500" night={night}>
            <div className="flex h-full w-full items-end gap-1">
              {bars.map((height, i) => (
                <div key={i} className="flex-1 rounded-t bg-amber-400 transition-all duration-700" style={{ height: `${height}%` }} />
              ))}
            </div>
          </Tile>

          <Tile icon={Cat} label="Captain Whiskers" value={CAT_SPOTS[spot]} note="Last seen a moment ago, asleep" accent="text-pink-500" night={night}>
            <button
              type="button"
              onClick={() => setSpot((spot + 1) % CAT_SPOTS.length)}
              className="mb-1 rounded-full bg-pink-500 px-4 py-2 text-sm font-medium text-white transition hover:bg-pink-600 active:scale-95"
            >
              Look again
            </button>
          </Tile>
        </div>
      </div>
    </main>
  );
}
