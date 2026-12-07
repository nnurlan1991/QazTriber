/**
 * Самоудаление аккаунта из desktop-приложения.
 * Авторизация — Firebase ID token владельца; uid берётся только из токена.
 */

import { Router } from "express";
import { getAdminAuth } from "../firebase.js";
import { deleteOwnAccount } from "../userService.js";

export const accountRouter = Router();

accountRouter.delete("/", async (req, res) => {
  const header = req.headers.authorization ?? "";
  const token = header.startsWith("Bearer ") ? header.slice(7) : "";
  if (!token) {
    res.status(401).json({ error: "Нет токена авторизации" });
    return;
  }

  let uid: string;
  try {
    const decoded = await getAdminAuth().verifyIdToken(token);
    const age = Date.now() / 1000 - (decoded.auth_time ?? 0);
    if (!decoded.auth_time || age > 10 * 60) {
      res.status(403).json({ error: "reauth_required", message: "Войдите ещё раз, чтобы удалить аккаунт" });
      return;
    }
    uid = decoded.uid;
  } catch {
    res.status(401).json({ error: "Сессия истекла. Войдите снова." });
    return;
  }

  try {
    await deleteOwnAccount(uid);
    res.json({ ok: true });
  } catch (e) {
    console.error("[account] delete failed:", (e as Error).message);
    res.status(500).json({ error: "Не удалось удалить аккаунт. Попробуйте позже." });
  }
});