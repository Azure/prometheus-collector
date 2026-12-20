package main

import (
	"context"
	"sync"
	"time"
)

const telemetryShutdownTimeout = 3 * time.Second

var pluginTelemetry = newTelemetryLifecycle()

type telemetryLifecycle struct {
	ctx      context.Context
	cancel   context.CancelFunc
	workers  sync.WaitGroup
	flushMu  sync.RWMutex
	stopped  bool
	stopOnce sync.Once
	done     chan struct{}
}

func newTelemetryLifecycle() *telemetryLifecycle {
	ctx, cancel := context.WithCancel(context.Background())
	return &telemetryLifecycle{ctx: ctx, cancel: cancel, done: make(chan struct{})}
}

func (l *telemetryLifecycle) start(worker func(context.Context)) {
	l.workers.Add(1)
	go func() {
		defer l.workers.Done()
		worker(l.ctx)
	}()
}

func (l *telemetryLifecycle) shutdown(timeout time.Duration) bool {
	l.stopOnce.Do(func() {
		l.cancel()
		go func() {
			// Exclude in-flight and future Fluent Bit flushes before closing the SDK channel.
			l.flushMu.Lock()
			defer l.flushMu.Unlock()
			l.stopped = true
			l.workers.Wait()
			flushExportFailureTraceSummaries()
			if TelemetryClient != nil {
				<-TelemetryClient.Channel().Close(timeout)
			}
			close(l.done)
		}()
	})

	timer := time.NewTimer(timeout)
	defer timer.Stop()
	select {
	case <-l.done:
		return true
	case <-timer.C:
		return false
	}
}

func waitForTelemetryTick(ctx context.Context, ticks <-chan time.Time) bool {
	select {
	case <-ctx.Done():
		return false
	case <-ticks:
		return ctx.Err() == nil
	}
}
