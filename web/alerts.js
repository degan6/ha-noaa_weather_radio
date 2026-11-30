const alertsList = document.getElementById("recent-alerts");
const alertsStatus = document.getElementById("alerts-status");
const dateFormat = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium",
  timeStyle: "short",
});

function alertItem(alert) {
  const item = document.createElement("li");
  item.className = "list-group-item px-0";

  const title = document.createElement("strong");
  title.textContent = alert.event;
  item.append(title);

  const details = document.createElement("div");
  details.className = "small text-body-secondary";
  const time = document.createElement("time");
  time.dateTime = alert.received_at;
  time.textContent = dateFormat.format(new Date(alert.received_at));
  details.append(time);
  if (alert.locations.length) {
    details.append(" · ", alert.locations.join(", "));
  }
  item.append(details);

  return item;
}

async function refreshAlerts() {
  try {
    const response = await fetch("/alerts/recent.json", { cache: "no-store" });
    if (!response.ok) throw new Error("Could not load alerts");
    const alerts = await response.json();
    alertsList.replaceChildren(...alerts.map(alertItem));
    alertsStatus.textContent = alerts.length ? "" : "No alerts received yet.";
  } catch {
    alertsStatus.textContent = "Alerts are temporarily unavailable.";
  } finally {
    setTimeout(refreshAlerts, 60000);
  }
}

refreshAlerts();
