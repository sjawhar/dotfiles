import * as command from "@pulumi/command";
import type * as docker from "@pulumi/docker";
import * as pulumi from "@pulumi/pulumi";
import * as envoyInfra from "@sjawhar/envoy-infra";
import type { MachineConfig } from "./machines";
import { createProvider } from "./machines";

const cfg = new pulumi.Config("envoy");

const registry = cfg.require("registry");
const imageTag = cfg.require("imageTag");
const machines = cfg.requireObject<MachineConfig[]>("machines");
const natsUrl = cfg.require("natsUrl");

const registryAuth: docker.types.input.ProviderRegistryAuth[] = [
  { address: registry, username: "sjawhar", password: cfg.requireSecret("ghcrToken") },
];

const deployWatchdog = process.env.ENVOY_DEPLOY_WATCHDOG === "1";

for (const machine of machines) {
  const providers: pulumi.ProviderResource[] = [createProvider(machine, registryAuth)];
  let watchdog: envoyInfra.types.input.host.WatchdogArgs | undefined;
  if (machine.sshHost && deployWatchdog) {
    providers.push(new command.Provider(`command-${machine.name}`, {}));
    watchdog = { host: machine.sshHost.replace(/^ssh:\/\/([^@]*@)?/, "") };
  }
  new envoyInfra.host.Listener(
    machine.name,
    {
      machineId: machine.machineId,
      natsUrls: [natsUrl],
      image: `${registry}/envoy:${imageTag}`,
      hostBridge: "127.0.0.1",
      watchdog,
      adopt: {
        container: `listener-${machine.name}`,
        image: `envoy-image-${machine.name}`,
        ...(watchdog ? { watchdog: `watchdog-${machine.name}` } : {}),
      },
    },
    { providers }
  );
}
