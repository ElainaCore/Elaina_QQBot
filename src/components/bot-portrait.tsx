import { useState } from "react";
import type { ApiData } from "@/api";
import { botAvatar, botName } from "@/lib/bots";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";

export function BotPortrait({ bot, size = 34 }: { bot: ApiData; size?: number }) {
  const src = botAvatar(bot);
  const [failed, setFailed] = useState("");
  return (
    <Avatar size={size}>
      {src && src !== failed
        ? <AvatarImage src={src} onError={() => setFailed(src)} loading="lazy" />
        : <AvatarFallback className="bg-accent text-accent-foreground">{botName(bot).slice(0, 1)}</AvatarFallback>}
    </Avatar>
  );
}
